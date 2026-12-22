//! Timestamps are any `i64`: frames built from typed Arrow columns or the bindings are not
//! range-checked, so every check, the profile and the cross checks must survive instants near
//! the `i64` limits. Debug builds panic on overflow, so this test fails on any unchecked
//! timestamp arithmetic; release builds would wrap silently into nonsense windows.

use std::collections::BTreeMap;

use tabayyun_core::time::NS_PER_MIN;
use tabayyun_core::{
    CheckConfig, CheckContext, Compression, GroupKind, GroupMember, MemberRole, Profile, Quality, Registry,
    Scorer, SeriesFrame, SeriesGroup, SeriesMeta, Window,
};

/// Timestamp layouts that overflow naive differences, gap cuts or segment arithmetic.
fn layouts() -> Vec<(&'static str, Vec<i64>)> {
    let minutes = |n: i64| (0..n).map(|i| i * NS_PER_MIN).collect::<Vec<_>>();
    vec![
        ("both_limits", {
            let mut ts = minutes(300);
            ts[0] = i64::MIN;
            ts.push(i64::MAX);
            ts
        }),
        ("huge_steps", (0..26).map(|i| i64::MIN + 1 + i * (i64::MAX / 25)).collect()),
        ("near_max", (0..300).map(|i| i64::MAX - 300 * NS_PER_MIN + i * NS_PER_MIN).collect()),
        ("near_min", (0..300).map(|i| i64::MIN + i * NS_PER_MIN).collect()),
        ("far_outlier", {
            let mut ts = minutes(300);
            ts.push(i64::MAX - 1);
            ts
        }),
        ("two_points", vec![i64::MIN, i64::MAX]),
    ]
}

/// Values with a flat run, spikes, a level shift and a gap, so most checks do real work.
fn frame(id: &str, ts: Vec<i64>, offset: f64) -> SeriesFrame {
    let n = ts.len();
    let values = (0..n)
        .map(|i| match i {
            _ if i % 97 == 50 => f64::NAN,
            _ if i % 61 == 30 => 1_000.0,
            40..=80 => 5.0,
            _ if i > n / 2 => offset + 50.0 + (i % 7) as f64,
            _ => offset + (i % 7) as f64,
        })
        .collect();
    let quality = (0..n).map(|i| if i % 53 == 7 { Quality::Bad } else { Quality::Good }).collect();
    // Ingest times in reverse order, so latencies span both limits too.
    let ingest: Vec<i64> = ts.iter().rev().copied().collect();
    SeriesFrame::new(SeriesMeta::new(id), ts, values, quality).unwrap().with_ingest_ts(ingest).unwrap()
}

fn assert_windows(label: &str, findings: &[tabayyun_core::Finding]) {
    for f in findings {
        assert!(f.window.start <= f.window.end, "{label}: {} window {:?}", f.check_id, f.window);
    }
}

#[test]
fn single_series_checks_survive_extreme_timestamps() {
    for (name, ts) in layouts() {
        let f = frame("x", ts, 0.0);
        let profile = Profile::compute(&f);
        let ctx = CheckContext::from_frame(&f);
        assert!(ctx.window.start <= ctx.window.end, "{name}: context window");
        for c in [ctx.clone(), ctx.clone().with_profile(profile.clone())] {
            // Defaults, then every bucket and segment width at 1 ns, so their counts reach the
            // whole `i64` span.
            let narrowest = serde_json::json!({"bucket_ns": 1, "segment_ns": 1, "horizon_ns": 1});
            for (id, params) in Registry::builtin_ids()
                .iter()
                .flat_map(|id| [(id, serde_json::Value::Null), (id, narrowest.clone())])
            {
                let cfg = [CheckConfig { id: id.to_string(), params, enabled: true }];
                let out = Registry::run(&cfg, &f, &c).unwrap_or_else(|e| panic!("{name}: {id}: {e}"));
                assert_windows(&format!("{name}: {id}"), &out.findings);
            }
            let all = Registry::run(&Registry::default_configs(), &f, &c).unwrap();
            let report = Scorer::default().score_window("x", &all.findings, c.window);
            assert!((0.0..=100.0).contains(&report.overall), "{name}: score {}", report.overall);
            Scorer::default().score("x", &all.findings);
        }
        let (ts, values) = tabayyun_core::downsample::m4(&f, 4);
        assert_eq!(ts.len(), values.len(), "{name}: m4");
        assert!(ts.windows(2).all(|w| w[0] <= w[1]), "{name}: m4 order");
        assert_eq!((ts.first(), ts.last()), (f.ts.first(), f.ts.last()), "{name}: m4 keeps both ends");
    }
}

/// The compression rules of spec 075 compare run durations with CompMax and span windows
/// from the first to the last run: on a compressed series too, with the shortest and the
/// longest CompMax there is.
#[test]
fn compression_aware_checks_survive_extreme_timestamps() {
    use tabayyun_core::synth::inject;
    let three = ["tby.flatline", "tby.interpolation_artifacts", "tby.resolution_loss"];
    for (name, ts) in layouts() {
        for comp_max_ns in [1, i64::MAX] {
            let mut f = frame("x", ts.clone(), 0.0);
            f.meta.compression =
                Some(Compression { exc_dev: Some(0.5), comp_dev: Some(1.0), comp_max_ns: Some(comp_max_ns) });
            let ctx = CheckContext::from_frame(&f);
            for id in three {
                // Spec 074 validates `max_share` above 0; a tiny positive share still forces
                // the interpolation check to report on the layouts.
                for params in
                    [serde_json::Value::Null, serde_json::json!({"segment_ns": 1, "max_share": 1e-9})]
                {
                    let cfg = [CheckConfig { id: id.to_string(), params, enabled: true }];
                    let out = Registry::run(&cfg, &f, &ctx).unwrap_or_else(|e| panic!("{name}: {id}: {e}"));
                    assert_windows(&format!("{name}: {id}"), &out.findings);
                }
            }
            // The injectors of the tests work on the same layouts (sorted, as they expect).
            let (mut sorted, _) = f.normalized();
            let n = sorted.len();
            let kept = inject::compress(&mut sorted, 1.0, comp_max_ns);
            assert!(!kept.is_empty() && kept.len() <= n && kept.windows(2).all(|w| w[0] < w[1]), "{name}");
            inject::interpolate(&mut sorted, i64::MAX);
            assert!(
                sorted.len() <= 3 && sorted.ts.windows(2).all(|w| w[0] < w[1]),
                "{name}: {:?}",
                sorted.ts
            );
        }
    }
}

/// One group of each kind over members `a` and `b`, with `params` on every group.
fn groups(params: &serde_json::Value, tag: &str) -> Vec<SeriesGroup> {
    let member = |id: &str, role| GroupMember { series_id: id.into(), role };
    let pair = |input, output| vec![member("a", input), member("b", output)];
    [
        (GroupKind::Related, pair(MemberRole::Member, MemberRole::Member)),
        (GroupKind::Redundant, pair(MemberRole::Member, MemberRole::Member)),
        (GroupKind::Balance, pair(MemberRole::Input, MemberRole::Output)),
    ]
    .into_iter()
    .map(|(kind, members)| SeriesGroup {
        id: format!("{kind:?}-{tag}"),
        name: format!("{kind:?} {tag}"),
        kind,
        members,
        params: params.clone(),
    })
    .collect()
}

#[test]
fn cross_checks_survive_extreme_timestamps() {
    // Defaults, then a 1 ns grid and segment, which would need more bins than `align` builds.
    let mut all = groups(&serde_json::Value::Null, "default");
    all.extend(groups(&serde_json::json!({"grid": "1ns", "segment": "1ns"}), "narrowest"));
    for (name, ts) in layouts() {
        let frames = [frame("a", ts.clone(), 0.0), frame("b", ts, 0.5)];
        let profiles: BTreeMap<String, Profile> =
            frames.iter().map(|f| (f.meta.id.clone(), Profile::compute(f))).collect();
        let ctx = CheckContext {
            now_ns: i64::MAX,
            window: Window::new(i64::MIN, i64::MAX),
            profile: None,
            shut_in: None,
        };
        let out = Registry::run_multi(&Registry::default_multi_configs(), &frames, &profiles, &all, &ctx)
            .unwrap_or_else(|e| panic!("{name}: {e}"));
        for (id, o) in &out.per_series {
            assert_windows(&format!("{name}: {id}"), &o.findings);
        }
    }
}

#[test]
fn pv_checks_survive_extreme_timestamps() {
    // The checks that need a location (spec 043): solar position, solar days and the grid of an
    // irradiance group, at the ends of the longitude range too.
    let pv = ["energy.pv.irradiance_limits", "energy.pv.irradiance_consistency", "energy.pv.time_shift"];
    let narrowest =
        serde_json::json!({"min_duration": "", "min_days": 1, "shift_min": "1ns", "min_irradiance": 0});
    let member = |id: &str, role| GroupMember { series_id: id.into(), role };
    let site = SeriesGroup {
        id: "site".into(),
        name: "Site".into(),
        kind: GroupKind::Irradiance,
        members: vec![
            member("ghi", MemberRole::Ghi),
            member("dni", MemberRole::Dni),
            member("dhi", MemberRole::Dhi),
        ],
        params: serde_json::Value::Null,
    };
    for (name, ts) in layouts() {
        for (lat, lon, unit) in [(48.1, 11.6, "W/m2"), (-90.0, 180.0, "kW"), (90.0, -180.0, "W/m2")] {
            let frames: Vec<SeriesFrame> = [("ghi", 0.0), ("dni", 0.5), ("dhi", 1.0)]
                .into_iter()
                .map(|(id, offset)| {
                    let mut f = frame(id, ts.clone(), offset);
                    f.meta.unit = Some(unit.into());
                    (f.meta.latitude, f.meta.longitude) = (Some(lat), Some(lon));
                    f.meta.irradiance_component = serde_json::from_value(id.into()).ok();
                    f
                })
                .collect();
            for params in [serde_json::Value::Null, narrowest.clone()] {
                let configs: Vec<CheckConfig> = pv
                    .iter()
                    .map(|id| CheckConfig { id: id.to_string(), params: params.clone(), enabled: true })
                    .collect();
                for ctx in [
                    CheckContext::from_frame(&frames[0]),
                    CheckContext {
                        now_ns: i64::MAX,
                        window: Window::new(i64::MIN, i64::MAX),
                        profile: None,
                        shut_in: None,
                    },
                ] {
                    let groups = std::slice::from_ref(&site);
                    let out = Registry::run_multi(&configs, &frames, &BTreeMap::new(), groups, &ctx)
                        .unwrap_or_else(|e| panic!("{name} at {lat}, {lon}: {e}"));
                    for (id, o) in &out.per_series {
                        assert_windows(&format!("{name}: {id}"), &o.findings);
                        let skipped = o.skipped.iter().any(|s| s.1 == "latitude");
                        assert!(!skipped, "{name}: {id} has a location");
                    }
                }
            }
        }
    }
}

#[test]
fn plant_checks_survive_extreme_timestamps() {
    // The checks of spec 044 and 065: the days and positions of the daily curve of a PV plant,
    // with and without a location, the grid and wind-speed bins of a turbine group, the
    // wind-speed limits and the icing signature.
    let plant = [
        "energy.pv.clipping",
        "energy.wind.power_curve_outlier",
        "energy.wind.speed_limits",
        "energy.wind.icing",
        "energy.wind.event_log",
    ];
    let narrowest = serde_json::json!({
        "min_duration": "", "min_days": 1, "min_flat": "1ns", "power_min": 1e-9, "slope_max": 1e9,
        "min_bin": 1, "bin_width": 1e-9, "k": 1e-9, "derate": 1e-9, "temp_max": 1000.0,
        "min": -1000.0, "max": 1000.0,
    });
    let member = |id: &str, role| GroupMember { series_id: id.into(), role };
    let turbine = SeriesGroup {
        id: "wt".into(),
        name: "WT".into(),
        kind: GroupKind::Turbine,
        members: vec![
            member("p", MemberRole::Power),
            member("w", MemberRole::WindSpeed),
            member("t", MemberRole::Temperature),
            member("e", MemberRole::EventLog),
        ],
        params: serde_json::Value::Null,
    };
    for (name, ts) in layouts() {
        for location in [None, Some((48.1, 11.6)), Some((-90.0, 180.0)), Some((90.0, -180.0))] {
            let mut power = frame("p", ts.clone(), 0.0);
            power.meta.unit = Some("kW".into());
            power.meta.ac_capacity = Some(60.0);
            (power.meta.latitude, power.meta.longitude) = (location.map(|l| l.0), location.map(|l| l.1));
            let mut wind = frame("w", ts.clone(), 0.5);
            wind.meta.unit = Some("m/s".into());
            let mut temp = frame("t", ts.clone(), 0.0);
            temp.meta.unit = Some("°C".into());
            let log = frame("e", ts.clone(), 0.0);
            let frames = [power, wind, temp, log];
            for params in [serde_json::Value::Null, narrowest.clone()] {
                let configs: Vec<CheckConfig> = plant
                    .iter()
                    .map(|id| CheckConfig { id: id.to_string(), params: params.clone(), enabled: true })
                    .collect();
                for ctx in [
                    CheckContext::from_frame(&frames[0]),
                    CheckContext {
                        now_ns: i64::MAX,
                        window: Window::new(i64::MIN, i64::MAX),
                        profile: None,
                        shut_in: None,
                    },
                ] {
                    let groups = std::slice::from_ref(&turbine);
                    let out = Registry::run_multi(&configs, &frames, &BTreeMap::new(), groups, &ctx)
                        .unwrap_or_else(|e| panic!("{name} at {location:?}: {e}"));
                    for (id, o) in &out.per_series {
                        assert_windows(&format!("{name}: {id}"), &o.findings);
                        assert!(
                            o.skipped
                                .iter()
                                .all(|s| s.1 == "not a power series" || s.1 == "not a wind-speed series"),
                            "{name}: {:?}",
                            o.skipped
                        );
                    }
                }
            }
        }
    }
}

#[test]
fn reference_ratio_survives_extreme_timestamps() {
    // Spec 067: the plant and reference members in W/m², with and without a location, on the
    // layouts that overflow naive timestamp differences; the narrowest parameters too.
    let narrowest = serde_json::json!({
        "min_pairs": 1, "soiling_loss": 1e-9, "recovery_gain": 1e-9, "min_days": 2,
        "drift_change": 1e-9, "drift_min_days": 2, "min_irradiance": 0.0,
    });
    let member = |id: &str, role| GroupMember { series_id: id.into(), role };
    let group = SeriesGroup {
        id: "ref".into(),
        name: "Plant vs reference".into(),
        kind: GroupKind::Reference,
        members: vec![member("a", MemberRole::Plant), member("b", MemberRole::Reference)],
        params: serde_json::Value::Null,
    };
    let configs = |params: &serde_json::Value| {
        vec![CheckConfig { id: "energy.pv.reference_ratio".into(), params: params.clone(), enabled: true }]
    };
    for (name, ts) in layouts() {
        for location in [None, Some((48.1, 11.6)), Some((-90.0, 180.0)), Some((90.0, -180.0))] {
            let mut a = frame("a", ts.clone(), 0.0);
            a.meta.unit = Some("W/m2".into());
            (a.meta.latitude, a.meta.longitude) = (location.map(|l| l.0), location.map(|l| l.1));
            let mut b = frame("b", ts.clone(), 0.5);
            b.meta.unit = Some("W/m2".into());
            let frames = [a, b];
            for params in [serde_json::Value::Null, narrowest.clone()] {
                for ctx in [
                    CheckContext::from_frame(&frames[0]),
                    CheckContext {
                        now_ns: i64::MAX,
                        window: Window::new(i64::MIN, i64::MAX),
                        profile: None,
                        shut_in: None,
                    },
                ] {
                    let out = Registry::run_multi(
                        &configs(&params),
                        &frames,
                        &BTreeMap::new(),
                        std::slice::from_ref(&group),
                        &ctx,
                    )
                    .unwrap_or_else(|e| panic!("{name} at {location:?}: {e}"));
                    for (id, o) in &out.per_series {
                        assert_windows(&format!("{name}: {id}"), &o.findings);
                    }
                }
            }
        }
    }
}

#[test]
fn performance_ratio_survives_extreme_timestamps() {
    // Spec 068: the plant, reference and power members of a reference group, with and without
    // a location, on the layouts that overflow naive timestamp differences; the narrowest
    // parameters too.
    let narrowest = serde_json::json!({
        "min_pairs": 1, "max_gap": 1.0, "pr_min": 1e-9, "min_days": 2, "min_irradiance": 0.0,
    });
    let member = |id: &str, role| GroupMember { series_id: id.into(), role };
    let group = SeriesGroup {
        id: "ref".into(),
        name: "Plant vs reference".into(),
        kind: GroupKind::Reference,
        members: vec![
            member("a", MemberRole::Plant),
            member("b", MemberRole::Reference),
            member("p", MemberRole::Power),
        ],
        params: serde_json::Value::Null,
    };
    let configs = |params: &serde_json::Value| {
        vec![CheckConfig { id: "energy.pv.performance_ratio".into(), params: params.clone(), enabled: true }]
    };
    for (name, ts) in layouts() {
        for location in [None, Some((48.1, 11.6)), Some((-90.0, 180.0)), Some((90.0, -180.0))] {
            let mut a = frame("a", ts.clone(), 0.0);
            a.meta.unit = Some("W/m2".into());
            let mut b = frame("b", ts.clone(), 0.5);
            b.meta.unit = Some("W/m2".into());
            (a.meta.latitude, a.meta.longitude) = (location.map(|l| l.0), location.map(|l| l.1));
            let mut p = frame("p", ts.clone(), 0.0);
            p.meta.unit = Some("kW".into());
            p.meta.ac_capacity = Some(60.0);
            let frames = [a, b, p];
            for params in [serde_json::Value::Null, narrowest.clone()] {
                for ctx in [
                    CheckContext::from_frame(&frames[0]),
                    CheckContext {
                        now_ns: i64::MAX,
                        window: Window::new(i64::MIN, i64::MAX),
                        profile: None,
                        shut_in: None,
                    },
                ] {
                    let out = Registry::run_multi(
                        &configs(&params),
                        &frames,
                        &BTreeMap::new(),
                        std::slice::from_ref(&group),
                        &ctx,
                    )
                    .unwrap_or_else(|e| panic!("{name} at {location:?}: {e}"));
                    for (id, o) in &out.per_series {
                        assert_windows(&format!("{name}: {id}"), &o.findings);
                    }
                }
            }
        }
    }
}

#[test]
fn performance_trend_survives_extreme_timestamps() {
    // Spec 070: the same reference group through the falling-PR check, with and without a
    // location, on the layouts that overflow naive timestamp differences; the narrowest
    // parameters too.
    let narrowest = serde_json::json!({
        "min_pairs": 1, "max_gap": 1.0, "max_drop": 1e-9, "min_days": 3, "min_irradiance": 0.0,
    });
    let member = |id: &str, role| GroupMember { series_id: id.into(), role };
    let group = SeriesGroup {
        id: "ref".into(),
        name: "Plant vs reference".into(),
        kind: GroupKind::Reference,
        members: vec![
            member("a", MemberRole::Plant),
            member("b", MemberRole::Reference),
            member("p", MemberRole::Power),
        ],
        params: serde_json::Value::Null,
    };
    let configs = |params: &serde_json::Value| {
        vec![CheckConfig { id: "energy.pv.performance_trend".into(), params: params.clone(), enabled: true }]
    };
    for (name, ts) in layouts() {
        for location in [None, Some((48.1, 11.6)), Some((-90.0, 180.0)), Some((90.0, -180.0))] {
            let mut a = frame("a", ts.clone(), 0.0);
            a.meta.unit = Some("W/m2".into());
            let mut b = frame("b", ts.clone(), 0.5);
            b.meta.unit = Some("W/m2".into());
            (a.meta.latitude, a.meta.longitude) = (location.map(|l| l.0), location.map(|l| l.1));
            let mut p = frame("p", ts.clone(), 0.0);
            p.meta.unit = Some("kW".into());
            p.meta.ac_capacity = Some(60.0);
            let frames = [a, b, p];
            for params in [serde_json::Value::Null, narrowest.clone()] {
                for ctx in [
                    CheckContext::from_frame(&frames[0]),
                    CheckContext {
                        now_ns: i64::MAX,
                        window: Window::new(i64::MIN, i64::MAX),
                        profile: None,
                        shut_in: None,
                    },
                ] {
                    let out = Registry::run_multi(
                        &configs(&params),
                        &frames,
                        &BTreeMap::new(),
                        std::slice::from_ref(&group),
                        &ctx,
                    )
                    .unwrap_or_else(|e| panic!("{name} at {location:?}: {e}"));
                    for (id, o) in &out.per_series {
                        assert_windows(&format!("{name}: {id}"), &o.findings);
                    }
                }
            }
        }
    }
}

#[test]
fn statistics_channels_survives_extreme_timestamps() {
    // Spec 071: a mean with a min and a std channel on the layouts that overflow naive
    // timestamp differences; the narrowest parameters too.
    let narrowest = serde_json::json!({"tolerance": 0.0, "min_duration": "0s"});
    let member = |id: &str, role| GroupMember { series_id: id.into(), role };
    let group = SeriesGroup {
        id: "stats".into(),
        name: "Statistics".into(),
        kind: GroupKind::Statistics,
        members: vec![
            member("a", MemberRole::Mean),
            member("b", MemberRole::Min),
            member("c", MemberRole::Std),
        ],
        params: serde_json::Value::Null,
    };
    let configs = |params: &serde_json::Value| {
        vec![CheckConfig { id: "tby.statistics_channels".into(), params: params.clone(), enabled: true }]
    };
    for (name, ts) in layouts() {
        let mut a = frame("a", ts.clone(), 0.0);
        a.meta.unit = Some("m/s".into());
        let mut b = frame("b", ts.clone(), -1.0);
        b.meta.unit = Some("m/s".into());
        let mut c = frame("c", ts.clone(), 0.5);
        c.meta.unit = Some("m/s".into());
        let frames = [a, b, c];
        for params in [serde_json::Value::Null, narrowest.clone()] {
            for ctx in [
                CheckContext::from_frame(&frames[0]),
                CheckContext {
                    now_ns: i64::MAX,
                    window: Window::new(i64::MIN, i64::MAX),
                    profile: None,
                    shut_in: None,
                },
            ] {
                let out = Registry::run_multi(
                    &configs(&params),
                    &frames,
                    &BTreeMap::new(),
                    std::slice::from_ref(&group),
                    &ctx,
                )
                .unwrap_or_else(|e| panic!("{name}: {e}"));
                for (id, o) in &out.per_series {
                    assert_windows(&format!("{name}: {id}"), &o.findings);
                }
            }
        }
    }
}

/// Checks that report findings on a series.
fn firing(ts: Vec<i64>, values: Vec<f64>) -> std::collections::BTreeSet<String> {
    let f = SeriesFrame::with_default_quality(SeriesMeta::new("x"), ts, values).unwrap();
    let out = Registry::run(&Registry::default_configs(), &f, &CheckContext::from_frame(&f)).unwrap();
    out.findings.into_iter().map(|f| f.check_id).collect()
}

#[test]
fn a_stray_sample_at_i64_min_keeps_the_segment_checks_working() {
    // Twenty days of 10-minute data: quantized from day 10, eight times noisier from day 14.
    let (t0, step, n) = (1_704_067_200_000_000_000_i64, 10 * NS_PER_MIN, 20 * 144);
    let ts: Vec<i64> = (0..n).map(|i| t0 + i as i64 * step).collect();
    let values: Vec<f64> = (0..n)
        .map(|i| {
            let noise = ((i * 7919) % 101) as f64 / 100.0 - 0.5;
            match i / 144 {
                14.. => 20.0 + 8.0 * noise,
                10.. => (20.0 + noise).round(),
                _ => 20.0 + noise,
            }
        })
        .collect();
    let plain = firing(ts.clone(), values.clone());
    assert!(plain.contains("tby.noise_level") && plain.contains("tby.distribution_drift"), "{plain:?}");
    // One sample at `i64::MIN` in front: elapsed times from it exceed `i64::MAX`, and saturating
    // them put every later sample in a segment of its own, which silenced the segment checks.
    let stray =
        firing([i64::MIN].into_iter().chain(ts).collect(), [20.0].into_iter().chain(values).collect());
    assert!(plain.is_subset(&stray), "lost {:?}", plain.difference(&stray).collect::<Vec<_>>());
}
