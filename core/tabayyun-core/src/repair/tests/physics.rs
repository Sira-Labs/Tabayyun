//! `impute.clear_sky` and `impute.power_curve` (spec 066).

use super::*;
use crate::solar::{haurwitz_ghi, position};
use crate::synth::Rng;
use crate::time::days_from_civil;

const QUARTER: i64 = 15 * MIN;
const PER_DAY: usize = 96;
const LAT: f64 = 48.1;
const LON: f64 = 11.6;
const CAPACITY: f64 = 4.5;

fn clear_sky(days: usize) -> Op {
    Op::ImputeClearSky { days }
}

fn power_curve(bin_width: f64, min_bin: usize) -> Op {
    Op::ImputePowerCurve { bin_width, min_bin }
}

fn with_wind<'a>(wind: &'a SeriesFrame) -> Context<'a> {
    Context { wind_speed: Some(wind) }
}

fn reason(result: Result<Repaired>) -> String {
    match result {
        Err(Error::InvalidParams { reason, .. }) => reason,
        other => panic!("{other:?}"),
    }
}

/// The clear-sky irradiance at the plant, and whether the sun counts as up there.
fn clear(t: i64) -> f64 {
    haurwitz_ghi(position(t, LAT, LON).cos_zenith)
}

fn lit(t: i64) -> bool {
    clear(t) >= MIN_CLEAR_SKY
}

/// What the plant gives under a clear sky at `t`: the horizontal curve, leaning to the
/// afternoon as the modules of a plant turned west do.
fn plant(t: i64) -> f64 {
    let hours = t.rem_euclid(NS_PER_DAY) as f64 / NS_PER_HOUR as f64;
    0.004 * clear(t) * (1.0 + 0.08 * (hours - 11.0)).clamp(0.4, 1.6)
}

/// The metadata of the plant's power series.
fn plant_meta() -> SeriesMeta {
    let mut meta = SeriesMeta::new("pv");
    meta.expected_interval_ns = Some(QUARTER);
    (meta.latitude, meta.longitude) = (Some(LAT), Some(LON));
    meta.ac_capacity = Some(CAPACITY);
    meta
}

/// `days` days of the plant every 15 minutes from 1 May 2024: the clear-sky power times the
/// day's cloud factor, with noise of `noise` while the sun is up.
fn pv(days: usize, seed: u64, noise: f64, factor: impl Fn(usize, f64) -> f64) -> (Vec<i64>, Vec<f64>) {
    let mut rng = Rng::new(seed);
    let start = days_from_civil(2024, 5, 1) * NS_PER_DAY;
    let factors: Vec<f64> = (0..days).map(|d| factor(d, rng.uniform())).collect();
    let ts: Vec<i64> = (0..(days * PER_DAY) as i64).map(|i| start + i * QUARTER).collect();
    let values = ts
        .iter()
        .enumerate()
        .map(|(i, &t)| {
            let power = factors[i / PER_DAY] * plant(t);
            if lit(t) {
                (power + noise * rng.normal()).max(0.0)
            } else {
                0.0
            }
        })
        .collect();
    (ts, values)
}

/// The series without the samples `from..from + len`, and the window they were in.
fn gapped(meta: SeriesMeta, ts: &[i64], values: &[f64], from: usize, len: usize) -> (SeriesFrame, Window) {
    let keep = |i: &usize| !(from..from + len).contains(i);
    let raw = SeriesFrame::with_default_quality(
        meta,
        (0..ts.len()).filter(keep).map(|i| ts[i]).collect(),
        (0..ts.len()).filter(keep).map(|i| values[i]).collect(),
    )
    .unwrap();
    (raw, Window::new(ts[from], ts[from] + len as i64 * (ts[1] - ts[0])))
}

/// How far the energy of the samples `day` of `out` is from that of `truth`, as a share.
fn energy_error(out: &SeriesFrame, truth: &[f64], day: std::ops::Range<usize>) -> f64 {
    assert_eq!(out.len(), truth.len());
    let got: f64 = out.values[day.clone()].iter().sum();
    let want: f64 = truth[day].iter().sum();
    (got - want).abs() / want
}

/// Thirty days with a cloud factor of 0.5 to 1 each; day 14 is overcast.
fn cloudy_month(seed: u64) -> (Vec<i64>, Vec<f64>) {
    pv(30, seed, 0.03, |day, u| if day == 14 { 0.35 } else { 0.5 + 0.5 * u })
}

#[test]
fn clear_sky_fills_noon_of_a_cloudy_day_at_the_days_level() {
    for seed in [11, 66] {
        let (ts, values) = cloudy_month(seed);
        // Three hours around solar noon (11:14 UTC) of the overcast day.
        let (from, len) = (14 * PER_DAY + 39, 12);
        let (raw, window) = gapped(plant_meta(), &ts, &values, from, len);
        let day = 14 * PER_DAY..15 * PER_DAY;
        let out = repair(&raw, window, &clear_sky(4)).unwrap();
        assert_eq!((out.lineage.count(Action::Added), out.unrepaired), (len, 0));
        assert_eq!(out.frame.ts, ts);
        assert!(out.frame.quality[from..from + len].iter().all(|q| *q == E));
        let error = energy_error(&out.frame, &values, day.clone());
        assert!(error <= 0.10, "{error}");
        // The same time of the neighbouring days is at their level, not at this day's.
        let like = repair(&raw, window, &Op::ImputeLikeDay { days: 4, same_weekday: false }).unwrap();
        let like_error = energy_error(&like.frame, &values, day);
        assert!(error < like_error, "{error} against {like_error}");
    }
}

#[test]
fn clear_sky_fills_a_whole_day_among_days_of_like_weather() {
    for seed in [11, 66] {
        // Days 18 to 26 are much alike.
        let (ts, values) =
            pv(
                30,
                seed,
                0.03,
                |day, u| if (18..=26).contains(&day) { 0.78 + 0.06 * u } else { 0.4 + 0.6 * u },
            );
        let (from, len) = (22 * PER_DAY, PER_DAY);
        let (raw, window) = gapped(plant_meta(), &ts, &values, from, len);
        let out = repair(&raw, window, &clear_sky(4)).unwrap();
        assert_eq!((out.lineage.count(Action::Added), out.unrepaired), (len, 0));
        let error = energy_error(&out.frame, &values, from..from + len);
        assert!(error <= 0.10, "{error}");
        // Night samples are zero, and nothing is above the capacity.
        for (t, value) in ts[from..from + len].iter().zip(&out.frame.values[from..from + len]) {
            assert!(lit(*t) || *value == 0.0);
            assert!((0.0..=CAPACITY).contains(value));
        }
        // A smaller plant holds every estimate at its capacity; a physical maximum does too.
        let mut small = raw.clone();
        small.meta.ac_capacity = Some(2.0);
        let held = repair(&small, window, &clear_sky(4)).unwrap();
        let most = held.lineage.after.iter().copied().fold(0.0, f64::max);
        assert_eq!(most, 2.0);
        small.meta.physical_max = Some(1.5);
        let held = repair(&small, window, &clear_sky(4)).unwrap();
        assert_eq!(held.lineage.after.iter().copied().fold(0.0, f64::max), 1.5);
    }
}

#[test]
fn night_is_zero() {
    // One day alone has no neighbour: the night's gap is zero all the same, a hole in
    // daylight stays, and what the series holds at night is not looked at.
    let (ts, values) = pv(1, 3, 0.0, |_, _| 1.0);
    let mut raw = gapped(plant_meta(), &ts, &values, 4, 8).0;
    let noon = raw.ts.iter().position(|&t| t == ts[46]).unwrap();
    raw.values[noon] = NAN;
    let out = repair(&raw, Window::new(ts[0], ts[PER_DAY - 1]), &clear_sky(4)).unwrap();
    assert_eq!(
        (out.lineage.count(Action::Added), out.lineage.count(Action::Changed), out.unrepaired),
        (8, 0, 1)
    );
    assert!(out.lineage.after.iter().all(|v| *v == 0.0));
    assert!(out.lineage.ts.iter().all(|t| !lit(*t)));
    // A bad sample at night becomes zero as well.
    let mut raw = gapped(plant_meta(), &ts, &values, 4, 8).0;
    (raw.values[1], raw.quality[1]) = (-7.0, B);
    let out = repair(&raw, Window::new(ts[0], ts[3]), &clear_sky(1)).unwrap();
    assert_eq!(rows(&out.lineage), vec![(ts[1] / MIN, Action::Changed, "-7".into(), "0".into())]);
}

/// Without noise, a day at `level` among clear days, with its samples `from..from + len`
/// withheld: the estimates as shares of what the plant gives under a clear sky.
fn level_of_the_estimates(level: f64, from: usize, len: usize) -> Vec<f64> {
    let (ts, values) = pv(9, 1, 0.0, |day, _| if day == 4 { level } else { 1.0 });
    // No capacity: three times a clear day is more than the plant gives.
    let mut meta = plant_meta();
    meta.ac_capacity = None;
    let (raw, window) = gapped(meta, &ts, &values, 4 * PER_DAY + from, len);
    let out = repair(&raw, window, &clear_sky(4)).unwrap();
    assert_eq!(out.unrepaired, 0);
    (0..out.lineage.len())
        .filter(|&i| lit(out.lineage.ts[i]))
        .map(|i| out.lineage.after[i] / plant(out.lineage.ts[i]))
        .collect()
}

#[test]
fn the_day_level_needs_enough_of_the_day() {
    let near = |found: &[f64], want: f64| !found.is_empty() && found.iter().all(|l| (l - want).abs() < 1e-9);
    // From 06:00 UTC on nothing is left of the day: the two hours after sunrise carry a few
    // percent of its shape, too little to say what the day is like.
    let found = level_of_the_estimates(0.35, 24, 72);
    assert!(near(&found, 1.0), "{found:?}");
    // With the morning up to 10:00 UTC the day's own level is taken.
    let found = level_of_the_estimates(0.35, 40, 56);
    assert!(near(&found, 0.35), "{found:?}");
    // The level is held: a day ten times its neighbours counts as three times.
    let found = level_of_the_estimates(10.0, 40, 12);
    assert!(near(&found, MAX_LEVEL), "{found:?}");
    // What the day's samples carry is measured against MIN_DAY_SHARE of the whole day.
    let (ts, _) = pv(1, 1, 0.0, |_, _| 1.0);
    let share = |until: usize| {
        ts[..until].iter().filter(|t| lit(**t)).map(|t| plant(*t)).sum::<f64>()
            / ts.iter().filter(|t| lit(**t)).map(|t| plant(*t)).sum::<f64>()
    };
    assert!(share(24) < MIN_DAY_SHARE && share(40) > MIN_DAY_SHARE, "{} {}", share(24), share(40));
}

#[test]
fn the_ratio_follows_the_season() {
    // Seventy days without clouds or noise; day 35 is withheld and its references are the
    // thirty days before and after, over which the day grows by more than an hour.
    let (ts, values) = pv(70, 1, 0.0, |_, _| 1.0);
    let (from, len) = (35 * PER_DAY, PER_DAY);
    let (raw, window) = gapped(plant_meta(), &ts, &values, from, len);
    let lit_on = |day: usize| ts[day * PER_DAY..(day + 1) * PER_DAY].iter().filter(|t| lit(**t)).count();
    assert!(lit_on(35) >= lit_on(5) + 4, "{} {}", lit_on(35), lit_on(5));
    let out = repair(&raw, window, &clear_sky(30)).unwrap();
    assert_eq!((out.lineage.count(Action::Added), out.unrepaired), (len, 0));
    // The ratio to the clear-sky curve does not change with the day's length: every sample
    // is what the plant gives that day, the first of the morning included, which the
    // earlier days do not have.
    let day = from..from + len;
    for ((t, truth), got) in ts[day.clone()].iter().zip(&values[day.clone()]).zip(&out.frame.values[day]) {
        let want = if lit(*t) { *truth } else { 0.0 };
        assert!((got - want).abs() < 1e-9, "{got} for {want}");
    }
    // The mean of the same times of those days is not: it mixes shorter and longer days.
    let like = repair(&raw, window, &Op::ImputeLikeDay { days: 30, same_weekday: false }).unwrap();
    let worst = (from..from + len).map(|i| (like.frame.values[i] - values[i]).abs()).fold(0.0, f64::max);
    assert!(worst > 0.05, "{worst}");
}

#[test]
fn clear_sky_does_not_depend_on_the_unit_of_the_values() {
    let (ts, values) = cloudy_month(11);
    let (from, len) = (14 * PER_DAY + 39, 12);
    let mut meta = plant_meta();
    meta.ac_capacity = None;
    let (raw, window) = gapped(meta.clone(), &ts, &values, from, len);
    let plain = repair(&raw, window, &clear_sky(4)).unwrap();
    for unit in [1e160, 1e-160] {
        let scaled: Vec<f64> = values.iter().map(|v| v * unit).collect();
        let (raw, window) = gapped(meta.clone(), &ts, &scaled, from, len);
        let out = repair(&raw, window, &clear_sky(4)).unwrap();
        assert_eq!(out.unrepaired, 0);
        for (got, want) in out.lineage.after.iter().zip(&plain.lineage.after) {
            assert!((got / unit - want).abs() <= 1e-9 * want.abs().max(1.0), "{got} for {want} in {unit}");
        }
    }
    // The largest number there is, on every sample: where the sun stands higher than on the
    // neighbouring days the estimate would leave the numbers, and is not written.
    let huge = vec![f64::MAX; values.len()];
    let (raw, window) = gapped(meta, &ts, &huge, from, len);
    let out = repair(&raw, window, &clear_sky(4)).unwrap();
    assert!(out.lineage.after.iter().all(|v| v.is_finite() && *v >= 0.0));
    assert_eq!(out.lineage.len() + out.unrepaired, len);
}

#[test]
fn no_location_is_refused() {
    let (ts, values) = pv(3, 1, 0.0, |_, _| 1.0);
    let mut meta = plant_meta();
    (meta.latitude, meta.longitude) = (None, None);
    let (raw, window) = gapped(meta, &ts, &values, PER_DAY + 40, 4);
    let refused = "impute.clear_sky needs the series' location (latitude and longitude)";
    assert_eq!(reason(repair(&raw, window, &clear_sky(4))), refused);
    // As a step of a precedence too.
    let op = Op::ImputePrecedence { steps: vec![clear_sky(4), Op::ImputeZero {}] };
    assert_eq!(reason(repair(&raw, window, &op)), refused);
}

#[test]
fn parameters_the_operations_cannot_use_are_errors() {
    let (ts, values) = pv(3, 1, 0.0, |_, _| 1.0);
    let (raw, window) = gapped(plant_meta(), &ts, &values, PER_DAY + 40, 4);
    assert_eq!(reason(repair(&raw, window, &clear_sky(0))), "impute.clear_sky: days must be 1 to 60");
    assert_eq!(reason(repair(&raw, window, &clear_sky(61))), "impute.clear_sky: days must be 1 to 60");
    assert!(repair(&raw, window, &clear_sky(60)).is_ok());
    let wind =
        SeriesFrame::with_default_quality(SeriesMeta::new("w"), ts.clone(), vec![8.0; ts.len()]).unwrap();
    let run = |op: Op| reason(repair_with(&raw, window, &op, &with_wind(&wind)));
    let width = "impute.power_curve: bin_width must be a number above 0";
    for bad in [0.0, -0.5, f64::NAN, f64::INFINITY] {
        assert_eq!(run(power_curve(bad, 5)), width);
    }
    assert_eq!(run(power_curve(0.5, 0)), "impute.power_curve: min_bin must be at least 1");
    assert!(repair_with(&raw, window, &power_curve(0.5, 1), &with_wind(&wind)).is_ok());
    // Without the wind speed, and with one that is not sorted.
    let missing = "impute.power_curve needs the wind speed of the turbine";
    assert_eq!(reason(repair(&raw, window, &power_curve(0.5, 5))), missing);
    assert_eq!(reason(repair_with(&raw, window, &power_curve(0.5, 5), &Context::default())), missing);
    let op = Op::ImputePrecedence { steps: vec![Op::ImputeLinear { max_gap_ns: None }, power_curve(0.5, 5)] };
    assert_eq!(reason(repair(&raw, window, &op)), missing);
    let unsorted = at(&[1, 0], &[8.0, 9.0]);
    assert_eq!(
        reason(repair_with(&raw, window, &power_curve(0.5, 5), &with_wind(&unsorted))),
        "impute.power_curve: the wind-speed frame must be sorted by time"
    );

    // A series without a sampling interval, and one sampled less often than twice a day.
    let mut lone = at(&[0], &[NAN]);
    (lone.meta.latitude, lone.meta.longitude) = (Some(LAT), Some(LON));
    assert_eq!(
        reason(repair(&lone, w(0, 1), &clear_sky(4))),
        "impute.clear_sky needs the series' sampling interval"
    );
    assert_eq!(
        reason(repair_with(&lone, w(0, 1), &power_curve(0.5, 5), &with_wind(&wind))),
        "impute.power_curve needs the series' sampling interval"
    );
    lone.meta.expected_interval_ns = Some(NS_PER_DAY / 2 + 1);
    assert_eq!(
        reason(repair(&lone, w(0, 1), &clear_sky(4))),
        "impute.clear_sky needs a sampling interval of at most half a day"
    );
    lone.meta.expected_interval_ns = Some(NS_PER_DAY / 2);
    assert!(repair(&lone, w(0, 1), &clear_sky(4)).is_ok());
}

#[test]
fn the_operations_read_from_json_and_are_imputers() {
    let op: Op = serde_json::from_str(r#"{"method": "impute.clear_sky"}"#).unwrap();
    assert_eq!(op, clear_sky(4));
    let op: Op = serde_json::from_str(r#"{"method": "impute.clear_sky", "days": 9}"#).unwrap();
    assert_eq!(op, clear_sky(9));
    let op: Op = serde_json::from_str(r#"{"method": "impute.power_curve"}"#).unwrap();
    assert_eq!(op, power_curve(0.5, 5));
    let op: Op =
        serde_json::from_str(r#"{"method": "impute.power_curve", "bin_width": 1, "min_bin": 20}"#).unwrap();
    assert_eq!(op, power_curve(1.0, 20));
    assert_eq!((clear_sky(4).method(), op.method()), ("impute.clear_sky", "impute.power_curve"));
    assert!(clear_sky(4).is_imputing() && op.is_imputing());
    assert_eq!(METHODS.len(), 14);
    assert_eq!(METHODS[6..9], ["impute.kalman", "impute.clear_sky", "impute.power_curve"]);
    assert!(serde_json::from_str::<Op>(r#"{"method": "impute.clear_sky", "periods": 2}"#).is_err());
    assert!(serde_json::from_str::<Op>(r#"{"method": "impute.power_curve", "wind_speed": "w"}"#).is_err());
    assert!(serde_json::from_str::<Op>(r#"{"method": "impute.power_curve", "min_bin": -1}"#).is_err());
}

const TEN: i64 = 10 * MIN;
const PER_TURBINE_DAY: usize = 144;
const RATED: f64 = 2000.0;

/// The turbine's power at a wind speed: nothing below 3 m/s and above 25 m/s, a cubic up to
/// the rated power at 12 m/s.
fn curve(speed: f64) -> f64 {
    if !(3.0..=25.0).contains(&speed) {
        0.0
    } else {
        RATED * ((speed.powi(3) - 27.0) / (1728.0 - 27.0)).min(1.0)
    }
}

/// Sixty days of a turbine every 10 minutes: `(ts, wind speed, power)`. The wind wanders
/// around a level that swings over days and passes the cut-out speed on days 20 and 21; the
/// power is the curve with noise, and nothing for three hours on every fifth day.
fn turbine(seed: u64) -> (Vec<i64>, Vec<f64>, Vec<f64>) {
    let mut rng = Rng::new(seed);
    let n = 60 * PER_TURBINE_DAY;
    let ts: Vec<i64> = (0..n as i64).map(|i| i * TEN).collect();
    let mut gust = 0.0;
    let (mut wind, mut power) = (Vec::with_capacity(n), Vec::with_capacity(n));
    for i in 0..n {
        let day = i as f64 / PER_TURBINE_DAY as f64;
        let storm = if (20.0..21.5).contains(&day) { 16.0 } else { 0.0 };
        gust = 0.97 * gust + 0.4 * rng.normal();
        let speed = (9.0 + 5.0 * (std::f64::consts::TAU * day / 5.3).sin() + storm + gust).max(0.0);
        let stopped = (i / PER_TURBINE_DAY) % 5 == 2 && (60..78).contains(&(i % PER_TURBINE_DAY));
        wind.push(speed);
        power.push(if stopped { 0.0 } else { (curve(speed) + 20.0 * rng.normal()).max(-10.0) });
    }
    (ts, wind, power)
}

fn turbine_meta() -> SeriesMeta {
    let mut meta = SeriesMeta::new("power");
    meta.expected_interval_ns = Some(TEN);
    meta
}

fn wind_frame(ts: &[i64], wind: &[f64]) -> SeriesFrame {
    SeriesFrame::with_default_quality(SeriesMeta::new("wind"), ts.to_vec(), wind.to_vec()).unwrap()
}

#[test]
fn power_curve_fills_a_day_from_the_wind_speed() {
    for seed in [5, 44] {
        let (ts, wind, power) = turbine(seed);
        // Day 40 has no stop of its own.
        let (from, len) = (40 * PER_TURBINE_DAY, PER_TURBINE_DAY);
        let (raw, window) = gapped(turbine_meta(), &ts, &power, from, len);
        let speeds = wind_frame(&ts, &wind);
        let out = repair_with(&raw, window, &power_curve(0.5, 5), &with_wind(&speeds)).unwrap();
        assert_eq!(
            (out.method, out.lineage.count(Action::Added), out.unrepaired),
            ("impute.power_curve", len, 0)
        );
        assert_eq!(out.frame.ts, ts);
        assert!(out.frame.quality[from..from + len].iter().all(|q| *q == E));
        let error = energy_error(&out.frame, &power, from..from + len);
        assert!(error <= 0.10, "{error}");
        // The days around it had other wind: their mean is further off.
        let like = repair(&raw, window, &Op::ImputeLikeDay { days: 4, same_weekday: false }).unwrap();
        assert!(error < energy_error(&like.frame, &power, from..from + len));

        // Six timestamps of the day have no wind speed, one of them a bad one: they stay
        // and are counted.
        let mut partial = speeds.clone();
        partial.quality[from + 30] = B;
        let keep: Vec<usize> = (0..ts.len()).filter(|i| !(from + 50..from + 55).contains(i)).collect();
        let partial = SeriesFrame::new(
            partial.meta.clone(),
            keep.iter().map(|&i| partial.ts[i]).collect(),
            keep.iter().map(|&i| partial.values[i]).collect(),
            keep.iter().map(|&i| partial.quality[i]).collect(),
        )
        .unwrap();
        let out = repair_with(&raw, window, &power_curve(0.5, 5), &with_wind(&partial)).unwrap();
        assert_eq!((out.lineage.count(Action::Added), out.unrepaired), (len - 6, 6));
        let left: Vec<i64> =
            ts[from..from + len].iter().copied().filter(|t| !out.frame.ts.contains(t)).collect();
        let expected: Vec<i64> = [30, 50, 51, 52, 53, 54].iter().map(|i| ts[from + i]).collect();
        assert_eq!(left, expected);
    }
}

/// Power every minute from minute 0 with `NAN` for a hole, and the wind speed at each.
fn pairs(points: &[(f64, f64)]) -> (SeriesFrame, SeriesFrame) {
    let power: Vec<f64> = points.iter().map(|p| p.1).collect();
    let wind: Vec<f64> = points.iter().map(|p| p.0).collect();
    let mut raw = frame(&power);
    raw.meta.expected_interval_ns = Some(MIN);
    (raw, frame(&wind))
}

/// The estimate at each of `speeds`, None where the timestamp stays unrepaired, on a curve
/// made of `known` pairs `(wind speed, power)`.
fn estimates(known: &[(f64, f64)], speeds: &[f64], op: &Op) -> Vec<Option<f64>> {
    let mut points = known.to_vec();
    points.extend(speeds.iter().map(|s| (*s, NAN)));
    let (raw, wind) = pairs(&points);
    let n = points.len() as i64;
    let out = repair_with(&raw, w(0, n), op, &with_wind(&wind)).unwrap();
    let found: Vec<Option<f64>> =
        out.frame.values[known.len()..].iter().map(|v| Some(*v).filter(|v| v.is_finite())).collect();
    assert_eq!(out.unrepaired, found.iter().filter(|f| f.is_none()).count());
    assert_eq!(out.lineage.count(Action::Changed), found.iter().flatten().count());
    assert_eq!(out.frame.values[..known.len()], raw.values[..known.len()]);
    found
}

#[test]
fn the_curve_is_not_extended() {
    // Five pairs in the bin from 4 to 4.5 m/s, five in the next one, four in the one after.
    let mut known = Vec::new();
    known.extend([(4.25, 100.0); 5]);
    known.extend([(4.75, 200.0); 5]);
    known.extend([(5.25, 300.0); 4]);
    let found =
        estimates(&known, &[4.25, 4.5, 4.625, 4.75, 4.9, 4.1, 5.2, 3.9, 6.0, -1.0], &power_curve(0.5, 5));
    assert_eq!(
        found,
        vec![
            // At the middle of a bin its centre, between two middles the line between them.
            Some(100.0),
            Some(150.0),
            Some(175.0),
            Some(200.0),
            // Past the last middle that has a neighbour, the bin's own centre.
            Some(200.0),
            Some(100.0),
            // A bin with too few pairs and the bins beyond have no value.
            None,
            None,
            None,
            None,
        ]
    );
    // With four pairs enough, the third bin has a centre and the line goes on to it.
    let found = estimates(&known, &[4.875, 5.125, 5.4, 5.5], &power_curve(0.5, 4));
    assert_eq!(found, vec![Some(225.0), Some(275.0), Some(300.0), None]);
    // Estimates are held within the series' physical limits.
    let mut points = known.clone();
    points.extend([(4.75, NAN), (4.25, NAN)]);
    let (mut raw, wind) = pairs(&points);
    (raw.meta.physical_min, raw.meta.physical_max) = (Some(120.0), Some(180.0));
    let out = repair_with(&raw, w(0, 16), &power_curve(0.5, 5), &with_wind(&wind)).unwrap();
    assert_eq!(out.lineage.after, vec![180.0, 120.0]);
    // A wind speed is the usable sample within half an interval: one a nanosecond further
    // away is none, and neither is a wind speed that is no number.
    let (raw, mut wind) = pairs(&points);
    wind.ts[15] += MIN / 2;
    let out = repair_with(&raw, w(0, 16), &power_curve(0.5, 5), &with_wind(&wind)).unwrap();
    assert_eq!((out.lineage.after.clone(), out.unrepaired), (vec![200.0, 100.0], 0));
    wind.ts[15] += 1;
    let out = repair_with(&raw, w(0, 16), &power_curve(0.5, 5), &with_wind(&wind)).unwrap();
    assert_eq!((out.lineage.after.clone(), out.unrepaired), (vec![200.0], 1));
    let (raw, mut wind) = pairs(&points);
    wind.values[14] = NAN;
    wind.quality[15] = Quality::Uncertain;
    let out = repair_with(&raw, w(0, 16), &power_curve(0.5, 5), &with_wind(&wind)).unwrap();
    assert_eq!((out.lineage.len(), out.unrepaired), (0, 2));
}

#[test]
fn the_curve_ignores_a_few_stopped_points() {
    // Seven pairs on the curve and three with no power in one bin: the median is on the curve.
    let mut known = vec![(8.1, 500.0); 7];
    known.extend([(8.2, 0.0); 3]);
    assert_eq!(estimates(&known, &[8.3], &power_curve(0.5, 5)), vec![Some(500.0)]);
    // When the stopped points are most of the bin, they are the curve there.
    let mut known = vec![(8.1, 500.0); 4];
    known.extend([(8.2, 0.0); 6]);
    assert_eq!(estimates(&known, &[8.3], &power_curve(0.5, 5)), vec![Some(0.0)]);
    // A power sample that is no measurement makes no pair: the bad 9999 are not the curve.
    let (mut raw, wind) =
        pairs(&[(8.1, 500.0), (8.1, 9999.0), (8.1, 9999.0), (8.1, 510.0), (8.1, 490.0), (8.2, NAN)]);
    (raw.quality[1], raw.quality[2]) = (B, Quality::Uncertain);
    let out = repair_with(&raw, w(5, 6), &power_curve(0.5, 3), &with_wind(&wind)).unwrap();
    assert_eq!(rows(&out.lineage), vec![(5, Action::Changed, "nan".into(), "500".into())]);
    // The largest numbers there are, of both signs, in neighbouring bins: the line between
    // them is a number.
    let mut known = vec![(8.25, f64::MAX); 3];
    known.extend([(8.75, -f64::MAX); 3]);
    let found = estimates(&known, &[8.5, 8.3], &power_curve(0.5, 3));
    assert!(found[0].is_some_and(|v| v.abs() <= f64::MAX * 1e-12), "{found:?}");
    assert!(found[1].is_some_and(|v| v > f64::MAX * 0.7), "{found:?}");
}

#[test]
fn power_curve_as_a_precedence_step_then_linear() {
    // Ten minutes of 100 at 4.25 m/s, then four holes: two with a wind speed the curve has,
    // one with a wind speed it does not have, one with none. The line takes what is left,
    // between the measurements around the gap and not from the curve's estimates.
    let mut points = vec![(4.25, 100.0); 10];
    points.extend([(4.3, NAN), (4.4, NAN), (9.0, NAN), (NAN, NAN), (4.25, 500.0)]);
    let (raw, wind) = pairs(&points);
    let op = Op::ImputePrecedence { steps: vec![power_curve(0.5, 5), Op::ImputeLinear { max_gap_ns: None }] };
    let out = repair_with(&raw, w(0, 15), &op, &with_wind(&wind)).unwrap();
    assert_eq!(
        out.steps,
        vec![
            StepFill { method: "impute.power_curve", filled: 2 },
            StepFill { method: "impute.linear", filled: 2 }
        ]
    );
    assert_eq!(out.unrepaired, 0);
    assert_eq!(out.frame.values[10..14], [100.0, 100.0, 340.0, 420.0]);
    // The curve after the line finds nothing left.
    let op = Op::ImputePrecedence { steps: vec![Op::ImputeLinear { max_gap_ns: None }, power_curve(0.5, 5)] };
    let out = repair_with(&raw, w(0, 15), &op, &with_wind(&wind)).unwrap();
    assert_eq!(out.steps[1], StepFill { method: "impute.power_curve", filled: 0 });
    // As a step the curve is made of the measurements, not of what an earlier step wrote:
    // the line's estimates at 4.3 and 4.4 m/s would pull the bin's median to 180.
    let mut points = vec![(4.25, 100.0); 3];
    points.extend([(4.3, NAN), (4.4, NAN), (4.3, NAN), (4.4, NAN), (9.0, 500.0), (20.0, NAN), (4.3, NAN)]);
    let (mut raw, wind) = pairs(&points);
    raw.values[8] = 600.0;
    raw.quality[8] = B;
    let op = Op::ImputePrecedence {
        steps: vec![Op::ImputeLinear { max_gap_ns: Some(6 * MIN) }, power_curve(0.5, 3)],
    };
    let out = repair_with(&raw, w(0, 10), &op, &with_wind(&wind)).unwrap();
    assert_eq!(out.frame.values[3..7], [180.0, 260.0, 340.0, 420.0]);
    assert_eq!((out.frame.values[9], out.unrepaired), (100.0, 1));
}

#[test]
fn clear_sky_as_a_precedence_step() {
    // The overcast day's noon, and the same hours of the four days before and after it: the
    // references of the overcast day are gone, and the line takes what the curve leaves.
    let (ts, values) = cloudy_month(11);
    let (from, len) = (14 * PER_DAY + 39, 12);
    let gone = |i: &usize| (10..=18).any(|day| (day * PER_DAY + 39..day * PER_DAY + 51).contains(i));
    let raw = SeriesFrame::with_default_quality(
        plant_meta(),
        (0..ts.len()).filter(|i| !gone(i)).map(|i| ts[i]).collect(),
        (0..ts.len()).filter(|i| !gone(i)).map(|i| values[i]).collect(),
    )
    .unwrap();
    let window = Window::new(ts[from], ts[from + len]);
    let alone = repair(&raw, window, &clear_sky(4)).unwrap();
    assert_eq!((alone.lineage.len(), alone.unrepaired), (0, len));
    let op = Op::ImputePrecedence { steps: vec![clear_sky(4), Op::ImputeLinear { max_gap_ns: None }] };
    let out = repair(&raw, window, &op).unwrap();
    assert_eq!(
        out.steps,
        vec![
            StepFill { method: "impute.clear_sky", filled: 0 },
            StepFill { method: "impute.linear", filled: len }
        ]
    );
    // With five days each way the curve has its references and leaves the line nothing.
    let op = Op::ImputePrecedence { steps: vec![clear_sky(5), Op::ImputeLinear { max_gap_ns: None }] };
    let out = repair(&raw, window, &op).unwrap();
    assert_eq!(out.steps[0], StepFill { method: "impute.clear_sky", filled: len });
    assert_eq!((out.steps[1].filled, out.unrepaired), (0, 0));
}

#[test]
fn a_far_gap_costs_only_what_can_be_filled() {
    // Two days of the plant every 15 minutes, three years of nothing, two more days.
    let n = 2 * PER_DAY as i64;
    let start = days_from_civil(2024, 5, 1) * NS_PER_DAY;
    let first: Vec<i64> = (0..n).map(|i| start + i * QUARTER).collect();
    let second: Vec<i64> = (0..n).map(|i| start + 1097 * NS_PER_DAY + i * QUARTER).collect();
    let ts: Vec<i64> = first.iter().chain(&second).copied().collect();
    let values: Vec<f64> = ts.iter().map(|t| if lit(*t) { plant(*t) } else { 0.0 }).collect();
    let raw = SeriesFrame::with_default_quality(plant_meta(), ts.clone(), values).unwrap();
    let all = Window::new(0, i64::MAX);
    let out = repair(&raw, all, &clear_sky(1)).unwrap();
    // Every night of the three years is zero; of the daylight, the day after the first two
    // and the day before the last two have the day beside them as their reference.
    let gap: Vec<i64> = (n..1097 * PER_DAY as i64).map(|i| start + i * QUARTER).collect();
    let near_data = |t: i64| t < first[0] + 3 * NS_PER_DAY || t >= second[0] - NS_PER_DAY;
    let nights = gap.iter().filter(|t| !lit(**t)).count();
    let days_with_reference = gap.iter().filter(|t| lit(**t) && near_data(**t)).count();
    assert!(days_with_reference > 60 && nights > 400 * 30);
    assert_eq!(out.lineage.count(Action::Added), nights + days_with_reference);
    assert_eq!(out.unrepaired, gap.len() - nights - days_with_reference);
    assert!(out.lineage.ts.iter().zip(&out.lineage.after).all(|(t, v)| lit(*t) || *v == 0.0));

    // In the polar summer the sun does not set: two samples 6 000 001 seconds apart on a
    // rhythm of a second, sixty days each way. 120 of those seconds have a reference, and
    // the weeks between them are counted, not visited.
    let second = 1_000_000_000;
    let june = days_from_civil(2024, 6, 1) * NS_PER_DAY + 12 * NS_PER_HOUR;
    let mut meta = SeriesMeta::new("s");
    meta.expected_interval_ns = Some(second);
    (meta.latitude, meta.longitude) = (Some(80.0), Some(0.0));
    let polar =
        SeriesFrame::with_default_quality(meta, vec![june, june + 6_000_001 * second], vec![1.0, 2.0])
            .unwrap();
    let out = repair(&polar, all, &clear_sky(60)).unwrap();
    assert_eq!((out.lineage.len(), out.unrepaired), (120, 6_000_000 - 120));
    assert_eq!(out.lineage.ts[0], june + NS_PER_DAY);
    assert!(out.lineage.after.iter().all(|v| v.is_finite() && *v > 0.0));

    // A turbine: two days every minute, three years of nothing, two more days. The wind
    // speed is there for the data and for one hour in the middle of the gap.
    let first: Vec<i64> = (0..2 * 24 * 60).map(|i| i * MIN).collect();
    let later: Vec<i64> = (0..2 * 24 * 60).map(|i| 1097 * NS_PER_DAY + i * MIN).collect();
    let ts: Vec<i64> = first.iter().chain(&later).copied().collect();
    let mut raw =
        SeriesFrame::with_default_quality(SeriesMeta::new("s"), ts.clone(), vec![5.0; ts.len()]).unwrap();
    raw.meta.expected_interval_ns = Some(MIN);
    let hour: Vec<i64> = (0..60).map(|i| 500 * NS_PER_DAY + i * MIN).collect();
    let wind_ts: Vec<i64> = first.iter().chain(&hour).chain(&later).copied().collect();
    let wind = |speed_in_gap: f64| {
        let speeds = wind_ts.iter().map(|t| if hour.contains(t) { speed_in_gap } else { 7.0 }).collect();
        SeriesFrame::with_default_quality(SeriesMeta::new("w"), wind_ts.clone(), speeds).unwrap()
    };
    let gap = 1095 * 24 * 60;
    let out = repair_with(&raw, all, &power_curve(0.5, 5), &with_wind(&wind(7.2))).unwrap();
    assert_eq!((out.lineage.count(Action::Added), out.unrepaired), (60, gap - 60));
    assert_eq!((out.lineage.ts[0], out.lineage.after[0]), (hour[0], 5.0));
    // A wind speed the curve does not have costs its own timestamps only.
    let out = repair_with(&raw, all, &power_curve(0.5, 5), &with_wind(&wind(12.0))).unwrap();
    assert_eq!((out.lineage.len(), out.unrepaired), (0, gap));
    // Without a curve nothing is looked for: every second between two samples is counted.
    let mut sparse =
        SeriesFrame::with_default_quality(SeriesMeta::new("s"), vec![0, 6_000_001 * second], vec![1.0, 2.0])
            .unwrap();
    sparse.meta.expected_interval_ns = Some(second);
    let out = repair_with(&sparse, all, &power_curve(0.5, 5), &with_wind(&wind(7.2))).unwrap();
    assert_eq!((out.lineage.len(), out.unrepaired), (0, 6_000_000));
}

#[test]
fn gaps_under_a_wind_speed_without_a_centre_cost_one_search_each() {
    // An hour of power every minute at 7 m/s makes the curve. Then 30 000 gaps: power at
    // the even minutes, which have no wind speed, and wind at the odd minutes, which have
    // no power. That wind is 12 m/s, where the curve has no centre, except at every
    // thousandth gap. Walking the later wind samples from each gap would take half a
    // billion steps; every gap is answered from the samples the curve covers.
    let gaps = 30_000i64;
    let first: Vec<i64> = (0..60).map(|m| m * MIN).collect();
    let even: Vec<i64> = (0..=gaps).map(|k| (60 + 2 * k) * MIN).collect();
    let odd: Vec<i64> = (0..gaps).map(|k| (61 + 2 * k) * MIN).collect();
    let ts: Vec<i64> = first.iter().chain(&even).copied().collect();
    let mut raw =
        SeriesFrame::with_default_quality(SeriesMeta::new("s"), ts.clone(), vec![5.0; ts.len()]).unwrap();
    raw.meta.expected_interval_ns = Some(MIN);
    let wind = |covered_every: usize| {
        let wind_ts: Vec<i64> = first.iter().chain(&odd).copied().collect();
        let speeds = (0..wind_ts.len())
            .map(|i| if i < 60 || (i - 60) % covered_every == covered_every - 1 { 7.0 } else { 12.0 })
            .collect();
        SeriesFrame::with_default_quality(SeriesMeta::new("w"), wind_ts, speeds).unwrap()
    };
    let all = Window::new(0, i64::MAX);
    let n = gaps as usize;
    let out = repair_with(&raw, all, &power_curve(0.5, 5), &with_wind(&wind(1000))).unwrap();
    assert_eq!((out.lineage.count(Action::Added), out.unrepaired), (30, n - 30));
    assert!(out.lineage.after.iter().all(|v| *v == 5.0));
    let filled: Vec<i64> = (0..30).map(|k| odd[k * 1000 + 999]).collect();
    assert_eq!(out.lineage.ts, filled);
    // With no gap under a speed the curve covers, nothing is written and all are counted.
    let out = repair_with(&raw, all, &power_curve(0.5, 5), &with_wind(&wind(usize::MAX))).unwrap();
    assert_eq!((out.lineage.len(), out.unrepaired), (0, n));
}

/// A frame of `any_frame` at a site where 1 January 1970 starts at night, around sunrise,
/// in daylight or around sunset.
fn any_site_frame() -> impl Strategy<Value = SeriesFrame> {
    let site = prop_oneof![
        Just((48.0, 11.0)),
        Just((-30.0, 70.0)),
        Just((-30.0, 76.0)),
        Just((-30.0, 82.0)),
        Just((-30.0, 175.0)),
        Just((-30.0, -82.0)),
        Just((-30.0, -90.0)),
        Just((-30.0, -100.0)),
    ];
    (any_frame(), site).prop_map(|(mut raw, (lat, lon))| {
        (raw.meta.latitude, raw.meta.longitude) = (Some(lat), Some(lon));
        raw
    })
}

/// A wind-speed frame on the rhythm of `any_frame`: speeds from 0 to 10 m/s, with holes.
fn any_wind() -> impl Strategy<Value = SeriesFrame> {
    any_frame().prop_map(|mut wind| {
        for speed in &mut wind.values {
            *speed = speed.abs() / 10.0;
        }
        wind
    })
}

/// Either operation with a few parameters.
fn any_physics_op() -> impl Strategy<Value = Op> {
    prop_oneof![
        (1..4usize).prop_map(clear_sky),
        (prop_oneof![Just(0.5), Just(2.0), Just(5.0)], 1..4usize)
            .prop_map(|(bin_width, min_bin)| power_curve(bin_width, min_bin)),
        (1..3usize, 1..3usize).prop_map(|(days, min_bin)| Op::ImputePrecedence {
            steps: vec![
                power_curve(2.0, min_bin),
                clear_sky(days),
                Op::ImputeLinear { max_gap_ns: Some(3 * MIN) }
            ]
        }),
    ]
}

/// The missing timestamps of a frame on a one-minute rhythm, in order.
fn missing_timestamps(raw: &SeriesFrame) -> Vec<i64> {
    let mut out = Vec::new();
    for pair in raw.ts.windows(2) {
        let mut t = pair[0] + MIN;
        while pair[1] - pair[0] > MIN + MIN / 2 && pair[1] - t > MIN / 2 {
            out.push(t);
            t += MIN;
        }
    }
    out
}

/// The usable samples of a frame as `(time, value)`.
fn usable_samples(raw: &SeriesFrame) -> Vec<(i64, f64)> {
    (0..raw.len())
        .filter(|&i| usable(raw.values[i], raw.quality[i]))
        .map(|i| (raw.ts[i], raw.values[i]))
        .collect()
}

proptest! {
    #![proptest_config(ProptestConfig::with_cases(600))]

    /// Raw never changes: the frame handed in is as it was, the samples outside the window
    /// come back untouched, and the lineage gives the raw samples back from the repaired frame.
    #[test]
    fn raw_never_changes(raw in any_site_frame(), wind in any_wind(), op in any_physics_op(), start in -5..400i64, length in 1..3000i64) {
        let window = w(start, start + length);
        let (kept, kept_wind) = (raw.clone(), wind.clone());
        let out = repair_with(&raw, window, &op, &with_wind(&wind)).unwrap();
        prop_assert_eq!(canonical(&raw), canonical(&kept));
        prop_assert_eq!(canonical(&wind), canonical(&kept_wind));
        prop_assert!(out.frame.is_sorted());
        prop_assert_eq!(canonical(&out.lineage.revert(&out.frame).unwrap()), canonical(&raw));
        prop_assert_eq!(&Lineage::diff(&raw, &out.frame), &out.lineage);
        prop_assert!(out.lineage.ts.iter().all(|t| (window.start..window.end).contains(t)));
        let outside = |f: &SeriesFrame| -> Vec<(i64, u64, u8)> {
            canonical(f).into_iter().filter(|r| !(window.start..window.end).contains(&r.0)).collect()
        };
        prop_assert_eq!(outside(&out.frame), outside(&raw));
    }

    /// What they write is finite and estimated, they never remove a sample or touch a usable
    /// one, and a second run leaves what the first wrote.
    #[test]
    fn they_only_estimate_and_a_second_run_keeps_it(raw in any_site_frame(), wind in any_wind(), op in any_physics_op(), start in -5..400i64, length in 1..3000i64) {
        let window = w(start, start + length);
        let out = repair_with(&raw, window, &op, &with_wind(&wind)).unwrap();
        let again = repair_with(&out.frame, window, &op, &with_wind(&wind)).unwrap();
        for lineage in [&out.lineage, &again.lineage] {
            prop_assert_eq!(lineage.count(Action::Removed), 0);
            for i in 0..lineage.len() {
                prop_assert!(lineage.after[i].is_finite());
                prop_assert_eq!(lineage.quality_after[i], Some(E));
                prop_assert!(lineage.quality_before[i].is_none_or(|q| !usable(lineage.before[i], q)));
            }
        }
        prop_assert!(again.unrepaired <= out.unrepaired);
    }

    /// Skipping ahead misses nothing and promises nothing: the clear-sky operation adds
    /// exactly the missing timestamps at which the sun is down or for which a plain search
    /// over all usable samples finds one with the sun up at the same time of another day.
    #[test]
    fn clear_sky_adds_every_timestamp_that_can_be_estimated(raw in any_site_frame(), days in 1..4usize) {
        let all = Window::new(-MIN, i64::MAX);
        let out = repair(&raw, all, &clear_sky(days)).unwrap();
        let (lat, lon) = raw.meta.location().unwrap();
        let up = |t: i64| haurwitz_ghi(position(t, lat, lon).cos_zenith) >= MIN_CLEAR_SKY;
        let known: Vec<i64> = usable_samples(&raw).into_iter().map(|s| s.0).filter(|t| up(*t)).collect();
        let has_reference = |t: i64| {
            (1..=days as i64).any(|k| known.iter().any(|u| (u - (t - k * NS_PER_DAY)).abs() <= MIN / 2 || (u - (t + k * NS_PER_DAY)).abs() <= MIN / 2))
        };
        let can = |t: i64| !up(t) || has_reference(t);
        let missing = missing_timestamps(&raw);
        let expected: Vec<i64> = missing.iter().copied().filter(|t| can(*t)).collect();
        let added: Vec<i64> = (0..out.lineage.len()).filter(|&i| out.lineage.action[i] == Action::Added).map(|i| out.lineage.ts[i]).collect();
        prop_assert_eq!(&added, &expected);
        let holes = (0..raw.len()).filter(|&i| !usable(raw.values[i], raw.quality[i])).count();
        prop_assert_eq!(out.unrepaired, missing.len() - expected.len() + holes - out.lineage.count(Action::Changed));
        // With the sun down the estimate is zero, and no estimate is below it.
        for i in 0..out.lineage.len() {
            prop_assert!(out.lineage.after[i] >= 0.0);
            prop_assert!(up(out.lineage.ts[i]) || out.lineage.after[i] == 0.0);
        }
    }

    /// The same for the power curve: it adds exactly the missing timestamps that have a
    /// usable wind speed within half an interval whose bin, by a plain count over all pairs,
    /// has a centre.
    #[test]
    fn power_curve_adds_every_timestamp_that_can_be_estimated(raw in any_frame(), wind in any_wind(), wide in any::<bool>(), min_bin in 1..4usize) {
        let all = Window::new(-MIN, i64::MAX);
        let bin_width = if wide { 2.0 } else { 0.5 };
        let out = repair_with(&raw, all, &power_curve(bin_width, min_bin), &with_wind(&wind)).unwrap();
        let speeds = usable_samples(&wind);
        // The wind speed at a time, as every imputer looks a sample up: the last usable one
        // before it or the first at or after it, whichever is nearer and within half a
        // minute; of two as near, the earlier.
        let speed_at = |t: i64| {
            let before = speeds.iter().rev().find(|s| s.0 < t);
            let after = speeds.iter().find(|s| s.0 >= t);
            let near = [before, after].into_iter().flatten().filter(|s| (s.0 - t).abs() <= MIN / 2);
            near.min_by_key(|s| (s.0 - t).abs()).map(|s| s.1)
        };
        let bin = |speed: f64| (speed / bin_width).floor() as i64;
        let paired: Vec<i64> = usable_samples(&raw).iter().filter_map(|s| speed_at(s.0)).map(bin).collect();
        let can = |t: i64| speed_at(t).is_some_and(|s| paired.iter().filter(|b| **b == bin(s)).count() >= min_bin);
        let missing = missing_timestamps(&raw);
        let expected: Vec<i64> = missing.iter().copied().filter(|t| can(*t)).collect();
        let added: Vec<i64> = (0..out.lineage.len()).filter(|&i| out.lineage.action[i] == Action::Added).map(|i| out.lineage.ts[i]).collect();
        prop_assert_eq!(&added, &expected);
        let holes = (0..raw.len()).filter(|&i| !usable(raw.values[i], raw.quality[i])).count();
        prop_assert_eq!(out.unrepaired, missing.len() - expected.len() + holes - out.lineage.count(Action::Changed));
        // An estimate lies between the smallest and the largest power the curve was made of.
        let powers: Vec<f64> = usable_samples(&raw).into_iter().map(|s| s.1).collect();
        let least = powers.iter().copied().fold(f64::INFINITY, f64::min);
        let most = powers.iter().copied().fold(f64::NEG_INFINITY, f64::max);
        prop_assert!(out.lineage.after.iter().all(|v| (least..=most).contains(v)));
    }
}
