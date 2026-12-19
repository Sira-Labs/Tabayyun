//! `impute.seasonal` and `impute.kalman` (spec 061).

use super::*;
use crate::synth::Rng;

const QUARTER: i64 = 15 * MIN;
const PER_DAY: usize = 96;

fn seasonal(periods: usize) -> Op {
    Op::ImputeSeasonal { period_ns: NS_PER_DAY, periods }
}

fn kalman(period_ns: Option<i64>, max_gap_ns: Option<i64>) -> Op {
    Op::ImputeKalman { period_ns, periods: 4, max_gap_ns }
}

/// Fourteen days every 15 minutes: a daily cycle, noise, and a level that swings slowly and
/// wanders. The same seed gives the same series.
fn drifting(seed: u64) -> (Vec<i64>, Vec<f64>) {
    let mut rng = Rng::new(seed);
    let mut walk = 0.0;
    let n = 14 * PER_DAY;
    let ts = (0..n as i64).map(|i| i * QUARTER).collect();
    let values = (0..n)
        .map(|i| {
            let day = i as f64 / PER_DAY as f64;
            let phase = std::f64::consts::TAU * day;
            walk += 0.15 * rng.normal();
            let cycle = 20.0 * phase.sin() + 8.0 * (2.0 * phase + 1.0).sin();
            let level = 15.0 * (phase / 9.0).sin() + walk;
            50.0 + cycle + level + rng.normal()
        })
        .collect();
    (ts, values)
}

/// The series without the samples `from..from + len`, and the window they were in.
fn without(ts: &[i64], values: &[f64], from: usize, len: usize) -> (SeriesFrame, Window) {
    let keep = |i: &usize| !(from..from + len).contains(i);
    let mut meta = SeriesMeta::new("s");
    meta.expected_interval_ns = Some(ts[1] - ts[0]);
    let raw = SeriesFrame::with_default_quality(
        meta,
        (0..ts.len()).filter(keep).map(|i| ts[i]).collect(),
        (0..ts.len()).filter(keep).map(|i| values[i]).collect(),
    )
    .unwrap();
    (raw, Window::new(ts[from], ts[from + len]))
}

/// The root mean square error of `op` on the gap `from..from + len`, as a share of the
/// series' range. Every sample of the gap must come back as an estimate.
fn gap_error(ts: &[i64], values: &[f64], from: usize, len: usize, op: &Op) -> f64 {
    let (raw, window) = without(ts, values, from, len);
    let out = repair(&raw, window, op).unwrap();
    assert_eq!((out.lineage.count(Action::Added), out.unrepaired), (len, 0), "{}", out.method);
    assert_eq!(out.frame.ts, ts);
    assert!(out.frame.quality[from..from + len].iter().all(|q| *q == E));
    let squares: f64 = (from..from + len).map(|i| (out.frame.values[i] - values[i]).powi(2)).sum();
    let least = values.iter().copied().fold(f64::INFINITY, f64::min);
    let most = values.iter().copied().fold(f64::NEG_INFINITY, f64::max);
    (squares / len as f64).sqrt() / (most - least)
}

/// The errors of `op` on a gap of 6 hours and one of 24 hours, for two series.
fn drifting_errors(op: &Op) -> Vec<f64> {
    let mut errors = Vec::new();
    for seed in [7, 61] {
        let (ts, values) = drifting(seed);
        errors.push(gap_error(&ts, &values, 6 * PER_DAY + 30, PER_DAY / 4, op));
        errors.push(gap_error(&ts, &values, 9 * PER_DAY + 10, PER_DAY, op));
    }
    errors
}

#[test]
fn seasonal_recovers_a_gap_on_a_drifting_daily_cycle() {
    let errors = drifting_errors(&seasonal(4));
    assert!(errors.iter().all(|e| *e <= 0.05), "{errors:?}");
}

#[test]
fn kalman_recovers_a_gap_on_a_drifting_daily_cycle() {
    let errors = drifting_errors(&kalman(Some(NS_PER_DAY), None));
    assert!(errors.iter().all(|e| *e <= 0.05), "{errors:?}");
}

#[test]
fn both_beat_like_day_when_the_level_drifts() {
    let like_day = drifting_errors(&Op::ImputeLikeDay { days: 4, same_weekday: false });
    let by_rhythm = drifting_errors(&seasonal(4));
    let by_level = drifting_errors(&kalman(Some(NS_PER_DAY), None));
    for i in 0..like_day.len() {
        assert!(
            by_rhythm[i] < like_day[i] && by_level[i] < like_day[i],
            "{by_rhythm:?} {by_level:?} {like_day:?}"
        );
    }
}

/// A day every minute: a slow wave with noise.
fn smooth_signal() -> (Vec<i64>, Vec<f64>) {
    let mut rng = Rng::new(34);
    let n = 24 * 60;
    let ts = (0..n as i64).map(|i| i * MIN).collect();
    let wave = |i: usize| 10.0 * (std::f64::consts::TAU * i as f64 / 720.0).sin();
    (ts, (0..n).map(|i| wave(i) + 0.2 * rng.normal()).collect())
}

#[test]
fn kalman_without_a_period_fills_a_short_gap() {
    let (ts, values) = smooth_signal();
    for from in [200, 500, 900] {
        let error = gap_error(&ts, &values, from, 60, &kalman(None, None));
        assert!(error <= 0.05, "{error} at {from}");
    }
    // The level between two observations is a line: the estimates lie between its ends.
    let (raw, window) = without(&ts, &values, 500, 60);
    let out = repair(&raw, window, &kalman(None, None)).unwrap();
    let filled = &out.frame.values[500..560];
    assert!(filled.windows(2).all(|p| (p[1] - p[0] - (filled[1] - filled[0])).abs() < 1e-9));
}

#[test]
fn kalman_does_not_depend_on_the_unit_of_the_values() {
    // The same signal in a unit where the square of a step leaves the numbers: the ratio
    // chosen and so the estimate are the same share of the values.
    let (ts, values) = smooth_signal();
    let (raw, window) = without(&ts, &values, 500, 60);
    let plain = repair(&raw, window, &kalman(None, None)).unwrap();
    for unit in [1e160, 1e-160] {
        let scaled: Vec<f64> = values.iter().map(|v| v * unit).collect();
        let (raw, window) = without(&ts, &scaled, 500, 60);
        let out = repair(&raw, window, &kalman(None, None)).unwrap();
        assert_eq!(out.unrepaired, 0);
        for (got, want) in out.frame.values[500..560].iter().zip(&plain.frame.values[500..560]) {
            assert!((got / unit - want).abs() <= 1e-9 * want.abs().max(1.0), "{got} for {want} in {unit}");
        }
    }
    // Three samples whose step squared is not a number any more: the rough series takes the
    // largest ratio, and the hole lands near the middle of its neighbours, not on the far one.
    let raw = frame(&[0.0, NAN, 1e160, 2e160]);
    let out = repair(&raw, w(1, 2), &kalman(None, None)).unwrap();
    let same = repair(&frame(&[0.0, NAN, 1.0, 2.0]), w(1, 2), &kalman(None, None)).unwrap();
    assert!((out.frame.values[1] / 1e160 - same.frame.values[1]).abs() < 1e-9);
    assert!((0.4..0.6).contains(&same.frame.values[1]), "{}", same.frame.values[1]);
}

#[test]
fn kalman_respects_max_gap() {
    let (ts, values) = smooth_signal();
    let (raw, window) = without(&ts, &values, 500, 60);
    // The samples around the gap are 61 minutes apart.
    let short = repair(&raw, window, &kalman(None, Some(60 * MIN))).unwrap();
    assert_eq!((short.unrepaired, short.lineage.len()), (60, 0));
    assert_eq!(canonical(&short.frame), canonical(&raw));
    let enough = repair(&raw, window, &kalman(None, Some(61 * MIN))).unwrap();
    assert_eq!((enough.unrepaired, enough.lineage.count(Action::Added)), (0, 60));
}

#[test]
fn kalman_does_not_extrapolate() {
    // Holes at both ends have an observation on one side only.
    let raw = frame(&[NAN, NAN, 3.0, 4.0, 5.0, NAN, 7.0, NAN]);
    let out = repair(&raw, w(0, 8), &kalman(None, None)).unwrap();
    assert_eq!((out.unrepaired, out.lineage.ts.clone()), (3, vec![5 * MIN]));
    assert!((out.lineage.after[0] - 6.0).abs() < 0.5);
    // Fewer than three observations give no estimate.
    let two = frame(&[1.0, NAN, 3.0]);
    let out = repair(&two, w(0, 3), &kalman(None, None)).unwrap();
    assert_eq!((out.unrepaired, out.lineage.len()), (1, 0));
    // A window before or after the data adds nothing.
    let outside = repair(&raw, w(10, 20), &kalman(None, None)).unwrap();
    assert!(outside.lineage.is_empty() && outside.frame.len() == 8 && outside.unrepaired == 0);
}

#[test]
fn kalman_takes_observations_from_its_context_only() {
    // One sample, a gap of 400 minutes, then a run of samples. From a window at the end of
    // the gap the first sample is further than the context reaches: nothing lies before.
    let mut ts = vec![0];
    ts.extend(401..420);
    let mut raw = at(&ts, &vec![2.0; ts.len()]);
    raw.meta.expected_interval_ns = Some(MIN);
    assert_eq!(CONTEXT_STEPS, 288);
    let far = repair(&raw, w(395, 401), &kalman(None, None)).unwrap();
    assert_eq!((far.unrepaired, far.lineage.len()), (6, 0));
    // A window that starts within the context of the first sample has it as an observation.
    let near = repair(&raw, w(288, 401), &kalman(None, None)).unwrap();
    assert_eq!((near.unrepaired, near.lineage.count(Action::Added)), (0, 113));
    assert!(near.lineage.after.iter().all(|v| *v == 2.0));
}

/// Hourly values for `days` days: the hour of the day plus `step` on the last day.
fn hourly(days: i64, step: f64) -> SeriesFrame {
    let ts: Vec<i64> = (0..days * 24).map(|h| h * NS_PER_HOUR).collect();
    let values =
        (0..days * 24).map(|h| (h % 24) as f64 + if h / 24 == days - 1 { step } else { 0.0 }).collect();
    SeriesFrame::with_default_quality(SeriesMeta::new("s"), ts, values).unwrap()
}

/// The frame without the samples at these hours.
fn missing(raw: &SeriesFrame, hours: &[i64]) -> SeriesFrame {
    let keep: Vec<usize> = (0..raw.len()).filter(|&i| !hours.contains(&(raw.ts[i] / NS_PER_HOUR))).collect();
    SeriesFrame::new(
        raw.meta.clone(),
        keep.iter().map(|&i| raw.ts[i]).collect(),
        keep.iter().map(|&i| raw.values[i]).collect(),
        keep.iter().map(|&i| raw.quality[i]).collect(),
    )
    .unwrap()
}

fn day(d: i64) -> Window {
    Window::new(d * NS_PER_DAY, (d + 1) * NS_PER_DAY)
}

#[test]
fn seasonal_fills_a_gap_at_the_end_from_one_edge() {
    // The last day runs 10 above the others, and its last five hours are holes: the rhythm of
    // the days before, at the level of the one sample before the gap.
    let mut raw = hourly(6, 10.0);
    let n = raw.len();
    raw.values[n - 5..].fill(NAN);
    let out = repair(&raw, day(5), &seasonal(2)).unwrap();
    assert_eq!((out.unrepaired, out.lineage.count(Action::Changed)), (0, 5));
    assert_eq!(out.lineage.after, vec![29.0, 30.0, 31.0, 32.0, 33.0]);
    assert!(out.lineage.quality_after.iter().all(|q| *q == Some(E)));
    // The same at the start, from the one sample after the gap.
    let mut raw = hourly(6, 0.0);
    raw.values[..3].fill(NAN);
    raw.values[3] = 7.0;
    let out = repair(&raw, day(0), &seasonal(2)).unwrap();
    assert_eq!(out.lineage.after, vec![4.0, 5.0, 6.0]);
    // Between two edges the offset runs on the line between theirs: 10 at hour 4, 0 at hour 8.
    let mut raw = missing(&hourly(5, 0.0), &[53, 54, 55]);
    let edge = raw.ts.iter().position(|&t| t == 52 * NS_PER_HOUR).unwrap();
    raw.values[edge] = 14.0;
    let out = repair(&raw, day(2), &seasonal(1)).unwrap();
    assert_eq!(out.lineage.after, vec![5.0 + 7.5, 6.0 + 5.0, 7.0 + 2.5]);
    // Kalman builds on both sides or not at all.
    let mut raw = hourly(6, 10.0);
    raw.values[n - 5..].fill(NAN);
    let out = repair(&raw, day(5), &kalman(Some(NS_PER_DAY), None)).unwrap();
    assert_eq!((out.unrepaired, out.lineage.len()), (5, 0));
}

#[test]
fn the_profile_needs_a_reference() {
    // Hours 5 to 7 are missing on all three days; with one period each way, day 1 has no
    // reference for them.
    let raw = missing(&hourly(3, 0.0), &[5, 6, 7, 29, 30, 31, 53, 54, 55]);
    for op in [seasonal(1), Op::ImputeKalman { period_ns: Some(NS_PER_DAY), periods: 1, max_gap_ns: None }] {
        let out = repair(&raw, day(1), &op).unwrap();
        assert_eq!((out.unrepaired, out.lineage.len()), (3, 0), "{}", out.method);
        assert_eq!(canonical(&out.frame), canonical(&raw));
    }
    // A longer period that has references fills them.
    let raw = missing(&hourly(5, 0.0), &[29, 30, 31, 53, 54, 55, 77, 78, 79]);
    let out = repair(&raw, day(2), &Op::ImputeSeasonal { period_ns: 2 * NS_PER_DAY, periods: 1 }).unwrap();
    assert_eq!((out.unrepaired, out.lineage.after.clone()), (0, vec![5.0, 6.0, 7.0]));
    // Kalman without a period needs none.
    let out = repair(&raw, day(2), &kalman(None, None)).unwrap();
    assert_eq!((out.unrepaired, out.lineage.count(Action::Added)), (0, 3));
}

#[test]
fn estimates_do_not_build_on_holes() {
    // Hour 4 of day 2 is a bad 999 beside the missing hours 5 to 7. As an edge it would lift
    // the whole gap; it is a hole, and is estimated with the others from hours 3 and 8.
    let mut raw = missing(&hourly(5, 0.0), &[53, 54, 55]);
    let bad = raw.ts.iter().position(|&t| t == 52 * NS_PER_HOUR).unwrap();
    raw.values[bad] = 999.0;
    raw.quality[bad] = B;
    for op in [seasonal(4), kalman(Some(NS_PER_DAY), None)] {
        let out = repair(&raw, day(2), &op).unwrap();
        assert_eq!(out.lineage.after, vec![4.0, 5.0, 6.0, 7.0], "{}", out.method);
        assert_eq!((out.unrepaired, out.lineage.count(Action::Changed)), (0, 1));
    }
    // An uncertain sample and a NaN are no observations for the smoother either.
    let mut flat = frame(&[5.0, 5.0, 5.0, 999.0, NAN, 5.0, 5.0]);
    flat.quality[3] = Quality::Uncertain;
    let out = repair(&flat, w(0, 7), &kalman(None, None)).unwrap();
    assert_eq!(out.frame.values, vec![5.0; 7]);
    // A second run finds nothing left, and leaves what the first wrote.
    let again = repair(&out.frame, w(0, 7), &kalman(None, None)).unwrap();
    assert!(again.lineage.is_empty() && again.unrepaired == 0);
}

#[test]
fn a_constant_series_is_filled_with_the_constant() {
    // Without noise every variance ratio fits alike and nothing is divided by the noise.
    for constant in [0.0, 42.5, -1e12] {
        let ts: Vec<i64> = (0..5 * 24).map(|h| h * NS_PER_HOUR).collect();
        let full = SeriesFrame::with_default_quality(SeriesMeta::new("s"), ts, vec![constant; 120]).unwrap();
        let mut raw = missing(&full, &[53, 54, 55]);
        raw.values[40] = NAN;
        let window = Window::new(0, 5 * NS_PER_DAY);
        for op in [seasonal(4), kalman(Some(NS_PER_DAY), None), kalman(None, None)] {
            let out = repair(&raw, window, &op).unwrap();
            assert_eq!(out.frame.values, vec![constant; 120], "{}", out.method);
            assert_eq!((out.unrepaired, out.lineage.len()), (0, 4));
        }
    }
    // Every observation on one timestamp: no time passes between them.
    let mut same = at(&[0, 1, 1, 1, 1, 2, 4], &[3.0; 7]);
    same.meta.expected_interval_ns = Some(MIN);
    let out = repair(&same, w(0, 5), &kalman(None, None)).unwrap();
    assert_eq!(rows(&out.lineage), vec![(3, Action::Added, "nan".into(), "3".into())]);
}

#[test]
fn parameters_the_operations_cannot_use_are_errors() {
    let raw = hourly(3, 0.0);
    let reason = |op: Op| match repair(&raw, day(1), &op) {
        Err(Error::InvalidParams { reason, .. }) => reason,
        other => panic!("{op:?} gave {other:?}"),
    };
    let with = |period_ns, periods| Op::ImputeSeasonal { period_ns, periods };
    assert_eq!(reason(with(NS_PER_DAY, 0)), "impute.seasonal: periods must be 1 to 60");
    assert_eq!(reason(with(NS_PER_DAY, 61)), "impute.seasonal: periods must be 1 to 60");
    assert_eq!(reason(with(0, 4)), "impute.seasonal: period_ns must be positive");
    assert_eq!(reason(with(-NS_PER_DAY, 4)), "impute.seasonal: period_ns must be positive");
    let below = "impute.seasonal: period_ns must be at least two sampling intervals";
    assert_eq!(reason(with(2 * NS_PER_HOUR - 1, 4)), below);
    assert!(repair(&raw, day(1), &with(2 * NS_PER_HOUR, 60)).is_ok());

    let with = |period_ns, periods, max_gap_ns| Op::ImputeKalman { period_ns, periods, max_gap_ns };
    assert_eq!(reason(with(Some(NS_PER_DAY), 0, None)), "impute.kalman: periods must be 1 to 60");
    assert_eq!(reason(with(Some(NS_PER_DAY), 61, None)), "impute.kalman: periods must be 1 to 60");
    assert_eq!(reason(with(Some(0), 4, None)), "impute.kalman: period_ns must be positive");
    assert_eq!(
        reason(with(Some(NS_PER_HOUR), 4, None)),
        "impute.kalman: period_ns must be at least two sampling intervals"
    );
    assert_eq!(reason(with(None, 4, Some(0))), "impute.kalman: max_gap_ns must be positive");
    assert_eq!(reason(with(None, 4, Some(-1))), "impute.kalman: max_gap_ns must be positive");
    // Without a period, `periods` is not looked at.
    assert!(repair(&raw, day(1), &with(None, 0, Some(1))).is_ok());

    // A series without a sampling interval.
    let lone = at(&[0], &[NAN]);
    let reason = |op: Op| match repair(&lone, w(0, 1), &op) {
        Err(Error::InvalidParams { reason, .. }) => reason,
        other => panic!("{op:?} gave {other:?}"),
    };
    assert_eq!(reason(seasonal(4)), "impute.seasonal needs the series' sampling interval");
    assert_eq!(reason(kalman(None, None)), "impute.kalman needs the series' sampling interval");
    assert_eq!(reason(kalman(Some(NS_PER_DAY), None)), "impute.kalman needs the series' sampling interval");
}

#[test]
fn the_operations_read_their_defaults_from_json() {
    let op: Op = serde_json::from_str(r#"{"method": "impute.seasonal"}"#).unwrap();
    assert_eq!(op, Op::ImputeSeasonal { period_ns: NS_PER_DAY, periods: 4 });
    let op: Op = serde_json::from_str(r#"{"method": "impute.kalman"}"#).unwrap();
    assert_eq!(op, Op::ImputeKalman { period_ns: None, periods: 4, max_gap_ns: None });
    let op: Op = serde_json::from_str(
        r#"{"method": "impute.kalman", "period_ns": 86400000000000, "periods": 2, "max_gap_ns": 60}"#,
    )
    .unwrap();
    assert_eq!(op, Op::ImputeKalman { period_ns: Some(NS_PER_DAY), periods: 2, max_gap_ns: Some(60) });
    assert!(serde_json::from_str::<Op>(r#"{"method": "impute.seasonal", "days": 2}"#).is_err());
    assert!(serde_json::from_str::<Op>(r#"{"method": "impute.kalman", "same_weekday": true}"#).is_err());
}

#[test]
fn a_far_gap_costs_only_what_can_be_filled() {
    // Two days every minute, three years of nothing, two more days.
    let first: Vec<i64> = (0..2 * 24 * 60).map(|i| i * MIN).collect();
    let second: Vec<i64> = (0..2 * 24 * 60).map(|i| 1097 * NS_PER_DAY + i * MIN).collect();
    let ts: Vec<i64> = first.iter().chain(&second).copied().collect();
    let raw =
        SeriesFrame::with_default_quality(SeriesMeta::new("s"), ts.clone(), vec![5.0; ts.len()]).unwrap();
    let all = Window::new(0, i64::MAX);
    let gap = 1095 * 24 * 60;
    let one = |period_ns| Op::ImputeKalman { period_ns, periods: 1, max_gap_ns: None };
    // One day at each end has the day beside it as its reference; the years between are
    // counted, not visited.
    for op in [Op::ImputeSeasonal { period_ns: NS_PER_DAY, periods: 1 }, one(Some(NS_PER_DAY))] {
        let out = repair(&raw, all, &op).unwrap();
        assert_eq!((out.lineage.count(Action::Added), out.unrepaired), (2 * 24 * 60, gap - 2 * 24 * 60));
        assert!(out.lineage.after.iter().all(|v| *v == 5.0), "{}", out.method);
        assert_eq!(out.lineage.ts[0], 2 * NS_PER_DAY);
        assert_eq!(*out.lineage.ts.last().unwrap(), 1097 * NS_PER_DAY - MIN);
    }
    // A gap above the limit is known to be one without walking it.
    let out = repair(&raw, all, &kalman(None, Some(NS_PER_DAY))).unwrap();
    assert_eq!((out.lineage.len(), out.unrepaired), (0, gap));
    // Sixty periods of a day each way across two samples 6 000 001 seconds apart on a rhythm
    // of a second: 120 of those seconds have a reference.
    let second = 1_000_000_000;
    let mut raw =
        SeriesFrame::with_default_quality(SeriesMeta::new("s"), vec![0, 6_000_001 * second], vec![1.0, 2.0])
            .unwrap();
    raw.meta.expected_interval_ns = Some(second);
    let out = repair(&raw, all, &seasonal(60)).unwrap();
    assert_eq!((out.lineage.len(), out.unrepaired), (120, 6_000_000 - 120));
    assert_eq!((out.lineage.ts[0], out.lineage.after[0]), (NS_PER_DAY, 1.0));
    // Two observations are too few for the smoother, and that costs nothing either.
    let out = repair(&raw, all, &kalman(None, None)).unwrap();
    assert_eq!((out.lineage.len(), out.unrepaired), (0, 6_000_000));
    // A smoother that could fill every second of a century stops at the limit.
    let mut raw = at(&[0, 1, 2], &[1.0, 2.0, 3.0]);
    raw.ts.push(100 * 365 * NS_PER_DAY);
    raw.values.push(4.0);
    raw.quality.push(G);
    raw.meta.expected_interval_ns = Some(second);
    assert!(repair(&raw, all, &kalman(None, None)).is_err());
}

#[test]
fn a_sum_that_is_no_number_is_not_written() {
    // Every sample is the largest number, the one before the gap the smallest: its offset
    // from the profile is not a number, and neither is an estimate that builds on it.
    let ts: Vec<i64> = (0..5 * 24).map(|h| h * NS_PER_HOUR).collect();
    let full = SeriesFrame::with_default_quality(SeriesMeta::new("s"), ts, vec![f64::MAX; 120]).unwrap();
    let mut raw = missing(&full, &[53, 54, 55]);
    let edge = raw.ts.iter().position(|&t| t == 52 * NS_PER_HOUR).unwrap();
    raw.values[edge] = -f64::MAX;
    let out = repair(&raw, day(2), &seasonal(1)).unwrap();
    assert_eq!((out.lineage.len(), out.unrepaired), (0, 3));
    // The smoother's observations leave the numbers with it; what it still writes is a number.
    let out = repair(&raw, day(2), &kalman(Some(NS_PER_DAY), None)).unwrap();
    assert!(out.lineage.after.iter().all(|v| v.is_finite()));
    assert_eq!(out.lineage.len() + out.unrepaired, 3);
    // Levels that leave the numbers give no estimate.
    let wild = frame(&[f64::MAX, -f64::MAX, NAN, f64::MAX, -f64::MAX]);
    let out = repair(&wild, w(0, 5), &kalman(None, None)).unwrap();
    assert!(out.lineage.after.iter().all(|v| v.is_finite()));
    assert_eq!(out.lineage.len() + out.unrepaired, 1);
}

#[test]
fn both_are_steps_of_a_precedence() {
    assert!(seasonal(4).is_imputing() && kalman(None, None).is_imputing());
    // Hours 5 to 7 are missing on days 1, 2 and 3. With one period each way the rhythm fills
    // days 1 and 3 from days 0 and 4; day 2 has no reference and is left to the line.
    let gaps: Vec<i64> = [1, 2, 3].iter().flat_map(|d| [5, 6, 7].map(|h| d * 24 + h)).collect();
    let raw = missing(&hourly(5, 0.0), &gaps);
    let window = Window::new(NS_PER_DAY, 4 * NS_PER_DAY);
    let op = Op::ImputePrecedence { steps: vec![seasonal(1), Op::ImputeLinear { max_gap_ns: None }] };
    let out = repair(&raw, window, &op).unwrap();
    assert_eq!(
        out.steps,
        vec![
            StepFill { method: "impute.seasonal", filled: 6 },
            StepFill { method: "impute.linear", filled: 3 }
        ]
    );
    assert_eq!((out.unrepaired, out.lineage.count(Action::Added)), (0, 9));
    assert_eq!(out.lineage.after, [5.0, 6.0, 7.0].repeat(3));
    assert_eq!(out.frame.ts, hourly(5, 0.0).ts);
    // The smoother as a step, after a step that leaves it the whole gap.
    let op = Op::ImputePrecedence {
        steps: vec![Op::ImputeLinear { max_gap_ns: Some(NS_PER_HOUR) }, kalman(Some(NS_PER_DAY), None)],
    };
    let out = repair(&raw, window, &op).unwrap();
    assert_eq!(
        out.steps,
        vec![
            StepFill { method: "impute.linear", filled: 0 },
            StepFill { method: "impute.kalman", filled: 9 }
        ]
    );
    assert_eq!(out.lineage.after, [5.0, 6.0, 7.0].repeat(3));
}

#[test]
fn as_a_step_they_do_not_build_on_what_an_earlier_step_wrote() {
    // Hourly for five days, each day 100 above the one before. Hour 12 of day 1 is a hole
    // the line fills with 112; hours 11 to 13 of day 2 are missing, too far apart for the
    // line. With one period each way the references of day 2's hour 12 are that estimate
    // and day 3's 312: only the measurement counts, so the profile is 312, not their mean 212.
    let mut full = hourly(5, 0.0);
    for (i, value) in full.values.iter_mut().enumerate() {
        *value += 100.0 * (i / 24) as f64;
    }
    let mut raw = missing(&full, &[59, 60, 61]);
    raw.values[36] = NAN;
    let window = Window::new(NS_PER_DAY, 3 * NS_PER_DAY);
    let line = Op::ImputeLinear { max_gap_ns: Some(2 * NS_PER_HOUR) };
    let value = |out: &Repaired, hour: i64| {
        out.frame.values[out.frame.ts.iter().position(|&t| t == hour * NS_PER_HOUR).unwrap()]
    };
    let out = repair(&raw, window, &Op::ImputePrecedence { steps: vec![line.clone(), seasonal(1)] }).unwrap();
    assert_eq!(
        out.steps,
        vec![
            StepFill { method: "impute.linear", filled: 1 },
            StepFill { method: "impute.seasonal", filled: 3 }
        ]
    );
    assert_eq!(value(&out, 36), 112.0);
    // The samples beside the gap lie on their own profile (the mean of days 1 and 3).
    assert_eq!((value(&out, 59), value(&out, 60), value(&out, 61)), (211.0, 312.0, 213.0));
    assert_eq!(out.unrepaired, 0);
    // Alone on the frame the line has filled, the estimate is a reference like any sample.
    let filled = repair(&raw, window, &line).unwrap();
    let alone = repair(&filled.frame, window, &seasonal(1)).unwrap();
    assert_eq!(value(&alone, 60), 212.0);
    // The smoother's profile and observations are the measurements too.
    let smoother = Op::ImputeKalman { period_ns: Some(NS_PER_DAY), periods: 1, max_gap_ns: None };
    let out = repair(&raw, window, &Op::ImputePrecedence { steps: vec![line, smoother] }).unwrap();
    assert_eq!(out.steps[1], StepFill { method: "impute.kalman", filled: 3 });
    assert!((value(&out, 60) - 312.0).abs() < 10.0, "{}", value(&out, 60));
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

proptest! {
    #![proptest_config(ProptestConfig::with_cases(600))]

    /// Skipping ahead misses nothing and promises nothing: both operations add exactly the
    /// missing timestamps a plain search over all usable samples says they can estimate.
    #[test]
    fn they_add_every_timestamp_that_can_be_estimated(raw in any_frame(), periods in 1..4usize, smoother in any::<bool>()) {
        let all = Window::new(-MIN, i64::MAX);
        let op = if smoother {
            Op::ImputeKalman { period_ns: Some(NS_PER_DAY), periods, max_gap_ns: None }
        } else {
            Op::ImputeSeasonal { period_ns: NS_PER_DAY, periods }
        };
        let out = repair(&raw, all, &op).unwrap();
        let known: Vec<i64> = (0..raw.len()).filter(|&i| usable(raw.values[i], raw.quality[i])).map(|i| raw.ts[i]).collect();
        let has_reference = |t: i64| {
            (1..=periods as i64).any(|k| known.iter().any(|u| (u - (t - k * NS_PER_DAY)).abs() <= MIN / 2 || (u - (t + k * NS_PER_DAY)).abs() <= MIN / 2))
        };
        // The smoother's observations are the usable samples that have a profile.
        let observed: Vec<i64> = known.iter().copied().filter(|t| has_reference(*t)).collect();
        let between = |t: i64| observed.len() >= 3 && observed.iter().any(|u| *u < t) && observed.iter().any(|u| *u > t);
        let can = |t: i64| has_reference(t) && (!smoother || between(t));
        let missing = missing_timestamps(&raw);
        let expected: Vec<i64> = missing.iter().copied().filter(|t| can(*t)).collect();
        let added: Vec<i64> = (0..out.lineage.len()).filter(|&i| out.lineage.action[i] == Action::Added).map(|i| out.lineage.ts[i]).collect();
        prop_assert_eq!(&added, &expected);
        let holes = (0..raw.len()).filter(|&i| !usable(raw.values[i], raw.quality[i])).count();
        prop_assert_eq!(out.unrepaired, missing.len() - expected.len() + holes - out.lineage.count(Action::Changed));
    }

    /// Without a period the smoother fills every missing timestamp between two usable samples
    /// that are close enough, like the line does.
    #[test]
    fn kalman_fills_what_linear_fills(raw in any_frame(), max_gap in proptest::option::of(1..20i64)) {
        let all = Window::new(-MIN, i64::MAX);
        let max_gap_ns = max_gap.map(|m| m * MIN);
        let known = (0..raw.len()).filter(|&i| usable(raw.values[i], raw.quality[i])).count();
        let line = repair(&raw, all, &Op::ImputeLinear { max_gap_ns }).unwrap();
        let out = repair(&raw, all, &kalman(None, max_gap_ns)).unwrap();
        if known >= 3 {
            prop_assert_eq!(&out.lineage.ts, &line.lineage.ts);
            prop_assert_eq!(out.unrepaired, line.unrepaired);
        } else {
            prop_assert!(out.lineage.is_empty());
        }
    }
}
