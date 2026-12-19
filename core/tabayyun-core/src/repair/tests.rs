use super::*;
use crate::frame::SeriesMeta;
use crate::time::{NS_PER_DAY, NS_PER_HOUR, NS_PER_MIN};
use proptest::prelude::*;

const MIN: i64 = NS_PER_MIN;
const G: Quality = Quality::Good;
const E: Quality = Quality::Estimated;
const B: Quality = Quality::Bad;
const NAN: f64 = f64::NAN;

fn frame(values: &[f64]) -> SeriesFrame {
    let ts = (0..values.len() as i64).map(|i| i * MIN).collect();
    SeriesFrame::with_default_quality(SeriesMeta::new("s"), ts, values.to_vec()).unwrap()
}

fn at(ts: &[i64], values: &[f64]) -> SeriesFrame {
    SeriesFrame::with_default_quality(
        SeriesMeta::new("s"),
        ts.iter().map(|t| t * MIN).collect(),
        values.to_vec(),
    )
    .unwrap()
}

fn w(start_min: i64, end_min: i64) -> Window {
    Window::new(start_min * MIN, end_min * MIN)
}

/// Values with NaN written as a marker, so slices compare with `assert_eq`.
fn shown(values: &[f64]) -> Vec<String> {
    values.iter().map(|v| if v.is_nan() { "nan".into() } else { format!("{v}") }).collect()
}

/// A frame's samples in an order that does not depend on how equal timestamps are arranged.
fn canonical(f: &SeriesFrame) -> Vec<(i64, u64, u8)> {
    let bits = |v: f64| if v.is_nan() { u64::MAX } else { (v + 0.0).to_bits() };
    let mut rows: Vec<_> = (0..f.len()).map(|i| (f.ts[i], bits(f.values[i]), f.quality[i].as_u8())).collect();
    rows.sort_unstable();
    rows
}

fn rows(l: &Lineage) -> Vec<(i64, Action, String, String)> {
    (0..l.len())
        .map(|i| {
            (l.ts[i] / MIN, l.action[i], shown(&[l.before[i]])[0].clone(), shown(&[l.after[i]])[0].clone())
        })
        .collect()
}

#[test]
fn mask_nulls_the_window_and_nothing_else() {
    let raw = frame(&[1.0, 2.0, 3.0, 4.0, 5.0]);
    let out = repair(&raw, w(1, 3), &Op::Mask {}).unwrap();
    assert_eq!(out.method, "mask");
    assert_eq!(shown(&out.frame.values), shown(&[1.0, NAN, NAN, 4.0, 5.0]));
    assert_eq!(out.frame.quality, vec![G, B, B, G, G]);
    assert_eq!(out.frame.ts, raw.ts);
    assert_eq!(
        rows(&out.lineage),
        vec![(1, Action::Changed, "2".into(), "nan".into()), (2, Action::Changed, "3".into(), "nan".into())]
    );
    assert_eq!(out.lineage.quality_before, vec![Some(G), Some(G)]);
    assert_eq!(out.lineage.quality_after, vec![Some(B), Some(B)]);
    // Masking what is masked already changes nothing.
    let again = repair(&out.frame, w(1, 3), &Op::Mask {}).unwrap();
    assert!(again.lineage.is_empty() && canonical(&again.frame) == canonical(&out.frame));
}

#[test]
fn clamp_pulls_values_to_the_bounds_as_estimated() {
    let raw = frame(&[-5.0, 50.0, 150.0, NAN, 99.0, 500.0]);
    let op = Op::Clamp { min: Some(0.0), max: Some(100.0) };
    let out = repair(&raw, w(0, 5), &op).unwrap();
    // The last sample is outside the window; the NaN stays a NaN.
    assert_eq!(shown(&out.frame.values), shown(&[0.0, 50.0, 100.0, NAN, 99.0, 500.0]));
    assert_eq!(out.frame.quality, vec![E, G, E, G, G, G]);
    assert_eq!(out.lineage.len(), 2);
    // Without bounds the series' physical limits are used; one bound alone works too.
    let mut percent = raw.clone();
    percent.meta.unit = Some("%".into());
    let by_unit = repair(&percent, w(0, 6), &Op::Clamp { min: None, max: None }).unwrap();
    assert_eq!(shown(&by_unit.frame.values), shown(&[0.0, 50.0, 100.0, NAN, 99.0, 100.0]));
    let upper = repair(&raw, w(0, 6), &Op::Clamp { min: None, max: Some(100.0) }).unwrap();
    assert_eq!(shown(&upper.frame.values), shown(&[-5.0, 50.0, 100.0, NAN, 99.0, 100.0]));
    assert!(repair(&raw, w(0, 6), &Op::Clamp { min: None, max: None }).is_err());
    assert!(repair(&raw, w(0, 6), &Op::Clamp { min: Some(2.0), max: Some(1.0) }).is_err());
    assert!(repair(&raw, w(0, 6), &Op::Clamp { min: Some(NAN), max: None }).is_err());
}

#[test]
fn dedupe_keeps_one_sample_per_timestamp() {
    let mut raw = at(&[0, 1, 1, 1, 2, 3, 3, 4, 4], &[1.0, 10.0, 20.0, 60.0, 2.0, 7.0, 7.0, NAN, 5.0]);
    raw.quality[7] = B;
    let run = |keep| repair(&raw, w(0, 5), &Op::Dedupe { keep }).unwrap();
    let first = run(Keep::First);
    assert_eq!(first.frame.ts, [0, 1, 2, 3, 4].map(|t| t * MIN));
    assert_eq!(shown(&first.frame.values), shown(&[1.0, 10.0, 2.0, 7.0, NAN]));
    assert_eq!(first.frame.quality, vec![G, G, G, G, B]);
    assert_eq!((first.lineage.len(), first.lineage.count(Action::Removed)), (4, 4));
    let last = run(Keep::Last);
    assert_eq!(shown(&last.frame.values), shown(&[1.0, 60.0, 2.0, 7.0, 5.0]));
    assert_eq!(last.frame.quality, vec![G; 5]);
    // The mean is over the usable samples and is an estimate; equal samples stay as they are.
    let mean = run(Keep::Mean);
    assert_eq!(shown(&mean.frame.values), shown(&[1.0, 30.0, 2.0, 7.0, 5.0]));
    assert_eq!(mean.frame.quality, vec![G, E, G, G, E]);
    assert_eq!(
        rows(&mean.lineage)[..3],
        [
            (1, Action::Changed, "10".to_string(), "30".to_string()),
            (1, Action::Removed, "20".to_string(), "nan".to_string()),
            (1, Action::Removed, "60".to_string(), "nan".to_string()),
        ]
    );
    // Duplicates outside the window stay.
    let part = repair(&raw, w(0, 2), &Op::Dedupe { keep: Keep::First }).unwrap();
    assert_eq!(part.frame.len(), 7);
}

#[test]
fn impute_linear_fills_holes_and_missing_timestamps() {
    // Minute 2 is a NaN, minute 3 is bad, minutes 5 and 6 are missing.
    let mut raw = at(&[0, 1, 2, 3, 4, 7, 8], &[0.0, 10.0, NAN, 999.0, 40.0, 70.0, 80.0]);
    raw.quality[3] = B;
    let out = repair(&raw, w(0, 9), &Op::ImputeLinear { max_gap_ns: None }).unwrap();
    assert_eq!(out.frame.ts, (0..9).map(|t| t * MIN).collect::<Vec<_>>());
    assert_eq!(out.frame.values, vec![0.0, 10.0, 20.0, 30.0, 40.0, 50.0, 60.0, 70.0, 80.0]);
    assert_eq!(out.frame.quality, vec![G, G, E, E, G, E, E, G, G]);
    assert_eq!(out.unrepaired, 0);
    assert_eq!((out.lineage.count(Action::Changed), out.lineage.count(Action::Added)), (2, 2));
    assert_eq!(out.lineage.quality_before, vec![Some(G), Some(B), None, None]);
    // Only the window is filled, with neighbours from outside it.
    let part = repair(&raw, w(5, 6), &Op::ImputeLinear { max_gap_ns: None }).unwrap();
    assert_eq!(rows(&part.lineage), vec![(5, Action::Added, "nan".into(), "50".into())]);
    // A gap above the limit stays as it is and is counted.
    let short = repair(&raw, w(0, 9), &Op::ImputeLinear { max_gap_ns: Some(2 * MIN) }).unwrap();
    assert_eq!(short.unrepaired, 4);
    assert!(short.lineage.is_empty());
    let enough = repair(&raw, w(0, 9), &Op::ImputeLinear { max_gap_ns: Some(3 * MIN) }).unwrap();
    assert_eq!((enough.unrepaired, enough.lineage.len()), (0, 4));
    assert!(repair(&raw, w(0, 9), &Op::ImputeLinear { max_gap_ns: Some(0) }).is_err());
}

#[test]
fn impute_linear_does_not_extrapolate() {
    // Holes at both ends have a usable sample on one side only.
    let raw = frame(&[NAN, NAN, 3.0, 4.0, NAN]);
    let out = repair(&raw, w(0, 5), &Op::ImputeLinear { max_gap_ns: None }).unwrap();
    assert_eq!(shown(&out.frame.values), shown(&raw.values));
    assert_eq!((out.unrepaired, out.lineage.len()), (3, 0));
    // A window before or after the data adds nothing.
    let outside = repair(&raw, w(10, 20), &Op::ImputeLinear { max_gap_ns: None }).unwrap();
    assert!(outside.lineage.is_empty() && outside.frame.len() == 5 && outside.unrepaired == 0);
    // Without a sampling interval only existing holes are filled.
    let two = at(&[0, 9], &[1.0, 10.0]);
    assert!(repair(&two, w(0, 10), &Op::ImputeLinear { max_gap_ns: None }).unwrap().lineage.is_empty());
}

#[test]
fn impute_like_day_takes_the_same_time_of_other_days() {
    // Hourly values for five days: the hour of day plus ten per day. Day 2 misses hours 5 to 7
    // (hour 6 as a bad sample, the others not there at all).
    let hour = NS_PER_HOUR;
    let mut ts = Vec::new();
    let mut values = Vec::new();
    for h in 0..5 * 24 {
        let (day, of_day) = (h / 24, h % 24);
        if day == 2 && (of_day == 5 || of_day == 7) {
            continue;
        }
        ts.push(h * hour);
        values.push(of_day as f64 + 10.0 * day as f64);
    }
    let mut raw = SeriesFrame::with_default_quality(SeriesMeta::new("s"), ts, values).unwrap();
    let bad = raw.ts.iter().position(|&t| t == (2 * 24 + 6) * hour).unwrap();
    raw.quality[bad] = B;
    let window = Window::new(2 * NS_PER_DAY, 3 * NS_PER_DAY);
    let out = repair(&raw, window, &Op::ImputeLikeDay { days: 1, same_weekday: false }).unwrap();
    // The mean of the day before (10 + hour) and the day after (30 + hour).
    assert_eq!(
        rows(&out.lineage).iter().map(|r| (r.0 / 60 - 48, r.1, r.3.clone())).collect::<Vec<_>>(),
        vec![
            (5, Action::Added, "25".to_string()),
            (6, Action::Changed, "26".to_string()),
            (7, Action::Added, "27".to_string())
        ]
    );
    assert_eq!(out.frame.len(), 5 * 24);
    assert!(out.lineage.quality_after.iter().all(|q| *q == Some(E)));
    // Two days each way: days 0, 1, 3 and 4 give the same mean here.
    let wide = repair(&raw, window, &Op::ImputeLikeDay { days: 2, same_weekday: false }).unwrap();
    assert_eq!(wide.lineage.after, vec![25.0, 26.0, 27.0]);
    // The same weekday is a week away, where this series has nothing.
    let weekly = repair(&raw, window, &Op::ImputeLikeDay { days: 4, same_weekday: true }).unwrap();
    assert_eq!((weekly.unrepaired, weekly.lineage.len()), (3, 0));
    assert!(repair(&raw, window, &Op::ImputeLikeDay { days: 0, same_weekday: false }).is_err());
    let lone = at(&[0], &[NAN]);
    assert!(repair(&lone, w(0, 1), &Op::ImputeLikeDay { days: 1, same_weekday: false }).is_err());
}

#[test]
fn impute_zero_fills_holes_and_missing_timestamps_with_zero() {
    // Minute 1 is a NaN, minute 3 is bad, minutes 5 and 6 are missing.
    let mut raw = at(&[0, 1, 2, 3, 4, 7, 8], &[0.0, NAN, 20.0, 999.0, 40.0, 70.0, 80.0]);
    raw.quality[3] = B;
    let out = repair(&raw, w(0, 9), &Op::ImputeZero {}).unwrap();
    assert_eq!(out.method, "impute.zero");
    assert_eq!(out.frame.ts, (0..9).map(|t| t * MIN).collect::<Vec<_>>());
    assert_eq!(out.frame.values, vec![0.0, 0.0, 20.0, 0.0, 40.0, 0.0, 0.0, 70.0, 80.0]);
    assert_eq!(out.frame.quality, vec![G, E, G, E, G, E, E, G, G]);
    assert_eq!((out.unrepaired, out.steps.len()), (0, 0));
    assert_eq!((out.lineage.count(Action::Changed), out.lineage.count(Action::Added)), (2, 2));
    // Only the window is filled.
    let part = repair(&raw, w(5, 6), &Op::ImputeZero {}).unwrap();
    assert_eq!(rows(&part.lineage), vec![(5, Action::Added, "nan".into(), "0".into())]);
    // Without an interval a single hole is still zero, with nothing to add around it.
    let lone = at(&[0], &[NAN]);
    let out = repair(&lone, w(0, 1), &Op::ImputeZero {}).unwrap();
    assert_eq!((out.frame.values, out.frame.quality), (vec![0.0], vec![E]));
}

#[test]
fn impute_zero_fills_the_windows_end_without_a_following_sample() {
    // Minutes 0 to 2 present, then nothing is read after them: the window runs to minute 6.
    let mut raw = at(&[0, 1, 2], &[1.0, 2.0, 3.0]);
    raw.meta.expected_interval_ns = Some(MIN);
    let out = repair(&raw, w(0, 6), &Op::ImputeZero {}).unwrap();
    assert_eq!(out.frame.ts, (0..6).map(|t| t * MIN).collect::<Vec<_>>());
    assert_eq!(out.frame.values, vec![1.0, 2.0, 3.0, 0.0, 0.0, 0.0]);
    assert_eq!((out.unrepaired, out.lineage.count(Action::Added)), (0, 3));
    // Before the frame's first sample the window fills on that sample's rhythm too.
    let out = repair(&raw, w(-3, 3), &Op::ImputeZero {}).unwrap();
    assert_eq!(out.frame.ts, (-3..3).map(|t| t * MIN).collect::<Vec<_>>());
    assert_eq!(out.frame.values, vec![0.0, 0.0, 0.0, 1.0, 2.0, 3.0]);
    // A window around a later piece of the frame: minutes 0 and 1 missing before minute 2.
    let later = at(&[3, 4, 5], &[3.0, 4.0, 5.0]);
    let mut later = later;
    later.meta.expected_interval_ns = Some(MIN);
    let out = repair(&later, w(0, 6), &Op::ImputeZero {}).unwrap();
    assert_eq!(out.frame.ts, (0..6).map(|t| t * MIN).collect::<Vec<_>>());
    assert_eq!(out.frame.values, vec![0.0, 0.0, 0.0, 3.0, 4.0, 5.0]);
}

#[test]
fn impute_zero_fills_a_window_that_ends_before_the_first_sample() {
    // The window lies inside an outage that began before the read margin: its timestamps
    // continue the first sample's rhythm back from below the window's end.
    let mut raw = at(&[10, 11, 12], &[1.0, 2.0, 3.0]);
    raw.meta.expected_interval_ns = Some(MIN);
    let out = repair(&raw, w(0, 6), &Op::ImputeZero {}).unwrap();
    let mut ts: Vec<i64> = (0..6).map(|t| t * MIN).collect();
    ts.extend([10 * MIN, 11 * MIN, 12 * MIN]);
    assert_eq!(out.frame.ts, ts);
    assert_eq!(out.frame.values, vec![0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 1.0, 2.0, 3.0]);
    assert_eq!(out.frame.quality, vec![E, E, E, E, E, E, G, G, G]);
    assert_eq!((out.unrepaired, out.lineage.count(Action::Added)), (0, 6));
    // A window that ends between two of its rhythm's timestamps keeps only those below the end.
    let out = repair(&raw, w(2, 5), &Op::ImputeZero {}).unwrap();
    assert_eq!(out.frame.ts, vec![2 * MIN, 3 * MIN, 4 * MIN, 10 * MIN, 11 * MIN, 12 * MIN]);
    assert_eq!(out.frame.values, vec![0.0, 0.0, 0.0, 1.0, 2.0, 3.0]);
    assert_eq!((out.unrepaired, out.lineage.count(Action::Added)), (0, 3));
}

#[test]
fn impute_zero_fills_an_empty_frame_to_the_windows_bounds() {
    // An outage wider than the read margin leaves the frame with no sample at all: the
    // window is still filled to its own bounds, on the interval's grid from its start
    // (spec 057), and is not reported as nothing to repair.
    let mut raw = at(&[], &[]);
    raw.meta.expected_interval_ns = Some(MIN);
    let out = repair(&raw, w(5, 9), &Op::ImputeZero {}).unwrap();
    assert_eq!(out.frame.ts, (5..9).map(|t| t * MIN).collect::<Vec<_>>());
    assert_eq!(out.frame.values, vec![0.0; 4]);
    assert_eq!(out.frame.quality, vec![E; 4]);
    assert_eq!((out.unrepaired, out.lineage.count(Action::Added)), (0, 4));
    // A window that ends between two grid points keeps the ones before its end.
    let out = repair(&raw, Window::new(5 * MIN, 6 * MIN + MIN / 2), &Op::ImputeZero {}).unwrap();
    assert_eq!(out.frame.ts, vec![5 * MIN, 6 * MIN]);
    // Without an interval there is nothing to tell which timestamps are missing.
    let bare = at(&[], &[]);
    let out = repair(&bare, w(5, 9), &Op::ImputeZero {}).unwrap();
    assert!(out.frame.is_empty());
    assert_eq!(out.unrepaired, 0);
    // A window of more than MAX_ADDED grid points is refused at once, before allocating.
    let mut huge = at(&[], &[]);
    huge.meta.expected_interval_ns = Some(1_000_000_000);
    let err = repair(&huge, Window::new(0, 6_000_001 * 1_000_000_000), &Op::ImputeZero {}).unwrap_err();
    assert!(err.to_string().contains("more than"), "{err}");
}

#[test]
fn impute_zero_refuses_a_lead_longer_than_the_limit_at_once() {
    // About 6 million one-second timestamps before the first sample: the count is known
    // before anything is allocated, so the call fails without walking them.
    let second = 1_000_000_000;
    let mut raw = SeriesFrame::with_default_quality(
        SeriesMeta::new("s"),
        vec![6_000_001 * second, 6_000_002 * second, 6_000_003 * second],
        vec![1.0, 2.0, 3.0],
    )
    .unwrap();
    raw.meta.expected_interval_ns = Some(second);
    let err = repair(&raw, Window::new(0, 6_000_004 * second), &Op::ImputeZero {}).unwrap_err();
    assert!(err.to_string().contains("more than"), "{err}");
    // A lead within the limit is still filled when the window ends before the first sample.
    let mut small = at(&[10, 11, 12], &[1.0, 2.0, 3.0]);
    small.meta.expected_interval_ns = Some(MIN);
    let out = repair(&small, w(0, 1), &Op::ImputeZero {}).unwrap();
    assert_eq!(out.frame.ts.first(), Some(&0));
    assert_eq!((out.frame.values[0], out.lineage.count(Action::Added)), (0.0, 1));
}

#[test]
fn impute_previous_year_skips_a_gap_without_references() {
    // Two samples 6 000 001 seconds apart on a one-second rhythm: there is nothing a year
    // earlier, so the gap is counted without being walked.
    let second = 1_000_000_000;
    let mut raw =
        SeriesFrame::with_default_quality(SeriesMeta::new("s"), vec![0, 6_000_001 * second], vec![1.0, 2.0])
            .unwrap();
    raw.meta.expected_interval_ns = Some(second);
    let all = Window::new(0, i64::MAX);
    let out = repair(&raw, all, &Op::ImputePreviousYear { years: 1 }).unwrap();
    assert_eq!((out.unrepaired, out.lineage.len(), out.frame.len()), (6_000_000, 0, 2));
}

/// The first hour of the days given as `(year, month, day)`, hourly values `base + h`.
fn days_hourly(days: &[(i64, u32, u32)], base: f64) -> SeriesFrame {
    let mut ts = Vec::new();
    let mut values = Vec::new();
    for &(year, month, day) in days {
        let start = crate::time::days_from_civil(year, month, day) * NS_PER_DAY;
        for hour in 0..24 {
            ts.push(start + hour * NS_PER_HOUR);
            values.push(base + hour as f64);
        }
    }
    let mut meta = SeriesMeta::new("s");
    meta.expected_interval_ns = Some(NS_PER_HOUR);
    SeriesFrame::with_default_quality(meta, ts, values).unwrap()
}

#[test]
fn impute_previous_year_takes_the_same_date_a_year_earlier() {
    // Hourly series on 1 March 2023 and 1 March 2024: hour 5 of 2024 is a NaN, hour 6 is bad
    // and hour 7 is not there at all.
    let mut raw = days_hourly(&[(2023, 3, 1), (2024, 3, 1)], 0.0);
    let day = crate::time::days_from_civil(2024, 3, 1) * NS_PER_DAY;
    let day_at = |h: i64| raw.ts.iter().position(|&t| t == day + h * NS_PER_HOUR).unwrap();
    let (five, six, seven) = (day_at(5), day_at(6), day_at(7));
    raw.values[five] = NAN;
    raw.quality[six] = B;
    raw.ts.remove(seven);
    raw.values.remove(seven);
    raw.quality.remove(seven);
    let window = Window::new(day, day + 12 * NS_PER_HOUR);
    let out = repair(&raw, window, &Op::ImputePreviousYear { years: 1 }).unwrap();
    // Hours 5, 6 and 7 of 2023 are 5, 6 and 7: the hole, the bad sample and the missing hour.
    assert_eq!(out.lineage.ts, vec![day + 5 * NS_PER_HOUR, day + 6 * NS_PER_HOUR, day + 7 * NS_PER_HOUR]);
    assert_eq!(
        rows(&out.lineage).iter().map(|r| (r.1, r.3.clone())).collect::<Vec<_>>(),
        vec![
            (Action::Changed, "5".to_string()),
            (Action::Changed, "6".to_string()),
            (Action::Added, "7".to_string())
        ]
    );
    assert!(out.lineage.quality_after.iter().all(|q| *q == Some(E)));
    // Two years: 2022 has no sample, so the 2023 value stands alone.
    let out = repair(&raw, window, &Op::ImputePreviousYear { years: 2 }).unwrap();
    assert_eq!(out.lineage.after, vec![5.0, 6.0, 7.0]);
    // Four years: only 2023 has a sample of the four, so the values stay 5, 6 and 7.
    let out = repair(&raw, window, &Op::ImputePreviousYear { years: 4 }).unwrap();
    assert_eq!((out.unrepaired, out.lineage.after.as_slice()), (0, &[5.0, 6.0, 7.0][..]));
    // Nothing a year back: nothing is estimated and nothing is left over to repair.
    let alone = days_hourly(&[(2024, 3, 1)], 0.0);
    let lone_window = Window::new(day, day + 12 * NS_PER_HOUR);
    let out = repair(&alone, lone_window, &Op::ImputePreviousYear { years: 1 }).unwrap();
    assert!(out.lineage.is_empty() && out.unrepaired == 0);
    assert!(repair(&raw, window, &Op::ImputePreviousYear { years: 0 }).is_err());
    assert!(repair(&raw, window, &Op::ImputePreviousYear { years: 5 }).is_err());
    let lone = at(&[0], &[NAN]);
    assert!(repair(&lone, w(0, 1), &Op::ImputePreviousYear { years: 1 }).is_err());
}

#[test]
fn impute_previous_year_holds_a_leap_day_with_the_days_around_it() {
    // 29 February 2024 at noon, with references at noon on 28 February 2023 and 29 February
    // 2020: one year back has no 29th, four years back does.
    let noon = |y, m, d| crate::time::days_from_civil(y, m, d) * NS_PER_DAY + 12 * NS_PER_HOUR;
    let ts = vec![noon(2020, 2, 29), noon(2023, 2, 28), noon(2024, 2, 29)];
    let mut meta = SeriesMeta::new("s");
    meta.expected_interval_ns = Some(NS_PER_HOUR);
    let mut raw = SeriesFrame::with_default_quality(meta, ts, vec![9.0, 7.0, NAN]).unwrap();
    raw.quality = vec![G, G, G];
    let window = Window::new(noon(2024, 2, 29), noon(2024, 2, 29) + NS_PER_HOUR);
    let one = repair(&raw, window, &Op::ImputePreviousYear { years: 1 }).unwrap();
    assert_eq!(one.lineage.after, vec![7.0]);
    let four = repair(&raw, window, &Op::ImputePreviousYear { years: 4 }).unwrap();
    assert_eq!(four.lineage.after, vec![8.0]);
}

#[test]
fn impute_previous_year_reaches_a_leap_day_through_a_sample_before_the_search() {
    // Noon on 28 February 2023, 28 February 2024 and 1 March 2024, hourly; the window starts
    // at 13:00 on 28 February 2024. The reference for noon on 29 February 2024 is noon on
    // 28 February 2023: it lies half an interval before the time the search looks at from
    // the window's start, and must still be kept — the gap is not walked past it.
    let noon = |y, m, d| crate::time::days_from_civil(y, m, d) * NS_PER_DAY + 12 * NS_PER_HOUR;
    let ts = vec![noon(2023, 2, 28), noon(2024, 2, 28), noon(2024, 3, 1)];
    let mut meta = SeriesMeta::new("s");
    meta.expected_interval_ns = Some(NS_PER_HOUR);
    let raw = SeriesFrame::with_default_quality(meta, ts, vec![7.0, 9.0, 11.0]).unwrap();
    let window = Window::new(noon(2024, 2, 28) + NS_PER_HOUR, noon(2024, 3, 1));
    let out = repair(&raw, window, &Op::ImputePreviousYear { years: 1 }).unwrap();
    assert_eq!(out.lineage.ts, vec![noon(2024, 2, 29)]);
    assert_eq!(out.lineage.after, vec![7.0]);
    assert_eq!(out.lineage.quality_after, vec![Some(E)]);
}

#[test]
fn impute_previous_year_fills_every_leap_day_hour_a_partial_reference_day_reaches() {
    // Hourly: 28 February 2023 has samples only up to 14:00, with nothing until 5 March; 2024
    // has samples up to 15:00 on 28 February, then 1 March 12:00. Hours 00:00-14:00 of
    // 29 February 2024 each have a reference at the same hour on 28 February 2023, so all
    // fifteen are filled; the skip must not pass over the earlier hours of the 29th.
    let at = |y, m, d, h| crate::time::days_from_civil(y, m, d) * NS_PER_DAY + h * NS_PER_HOUR;
    let mut ts = Vec::new();
    let mut values = Vec::new();
    for h in 0..=14 {
        ts.push(at(2023, 2, 28, h));
        values.push(100.0 + h as f64);
    }
    ts.push(at(2023, 3, 5, 0));
    values.push(1.0);
    for h in 0..=15 {
        ts.push(at(2024, 2, 28, h));
        values.push(200.0 + h as f64);
    }
    ts.push(at(2024, 3, 1, 12));
    values.push(2.0);
    let mut meta = SeriesMeta::new("s");
    meta.expected_interval_ns = Some(NS_PER_HOUR);
    let raw = SeriesFrame::with_default_quality(meta, ts, values).unwrap();
    let window = Window::new(at(2024, 2, 28, 0), at(2024, 3, 2, 0));
    let out = repair(&raw, window, &Op::ImputePreviousYear { years: 1 }).unwrap();
    let filled: Vec<(i64, f64)> = out
        .lineage
        .ts
        .iter()
        .copied()
        .zip(out.lineage.after.iter().copied())
        .filter(|(t, _)| *t >= at(2024, 2, 29, 0) && *t < at(2024, 3, 1, 0))
        .collect();
    let expected: Vec<(i64, f64)> = (0..=14).map(|h| (at(2024, 2, 29, h), 100.0 + h as f64)).collect();
    assert_eq!(filled, expected);
}

#[test]
fn impute_previous_year_reaches_a_leap_day_through_a_sample_before_its_reference_day() {
    // Hourly: samples at 23:40 on 27 February 2027, 22:00 on 28 February 2028 and 02:00 on
    // 29 February 2028. The 2027 sample lies 20 minutes before 28 February 00:00, which is
    // inside the half interval of the hour: it fills 29 February 2028 00:00 with 7.0, and
    // the skip must stop at the 29th — the same result whether the window starts before or
    // at the midnight (the other two hours, 23:00 and 01:00, have no reference).
    let at =
        |y, m, d, h, min| crate::time::days_from_civil(y, m, d) * NS_PER_DAY + h * NS_PER_HOUR + min * MIN;
    let ts = vec![at(2027, 2, 27, 23, 40), at(2028, 2, 28, 22, 0), at(2028, 2, 29, 2, 0)];
    let mut meta = SeriesMeta::new("s");
    meta.expected_interval_ns = Some(NS_PER_HOUR);
    let raw = SeriesFrame::with_default_quality(meta, ts, vec![7.0, 9.0, 11.0]).unwrap();

    let before = Window::new(at(2028, 2, 28, 22, 0), at(2028, 2, 29, 2, 0));
    let out = repair(&raw, before, &Op::ImputePreviousYear { years: 1 }).unwrap();
    assert_eq!(out.lineage.ts, vec![at(2028, 2, 29, 0, 0)]);
    assert_eq!(out.lineage.after, vec![7.0]);
    assert_eq!(out.lineage.quality_after, vec![Some(E)]);
    assert_eq!(out.unrepaired, 2);

    let midnight = Window::new(at(2028, 2, 29, 0, 0), at(2028, 2, 29, 2, 0));
    let out = repair(&raw, midnight, &Op::ImputePreviousYear { years: 1 }).unwrap();
    assert_eq!(out.lineage.ts, vec![at(2028, 2, 29, 0, 0)]);
    assert_eq!(out.lineage.after, vec![7.0]);
    assert_eq!(out.unrepaired, 1);
}

#[test]
fn impute_precedence_counts_the_added_samples_across_its_steps() {
    // `MAX_ADDED` bounds what the whole operation adds. `like_day` fills the missing minute
    // of 2 January and the 1,439 minutes of 3 January, and `zero` fills the long gap after
    // that; the total is exactly MAX_ADDED, and one more missing minute is refused. Either
    // step alone adds fewer than MAX_ADDED, so a count per step would let this through.
    let minute = NS_PER_MIN;
    let minutes_per_day = NS_PER_DAY / minute;
    let day1 = crate::time::days_from_civil(1970, 1, 1) * NS_PER_DAY;
    let build = |extra: i64| {
        let mut ts = Vec::new();
        let mut values = Vec::new();
        for m in 0..minutes_per_day {
            ts.push(day1 + m * minute);
            values.push(1.0 + m as f64);
        }
        for m in 0..minutes_per_day {
            if m == 700 {
                continue;
            }
            ts.push(day1 + NS_PER_DAY + m * minute);
            values.push(2.0 + m as f64);
        }
        let last = *ts.last().unwrap();
        // One minute of 2 January is missing, and `R - 1 + extra` minutes after 2 January's
        // last sample: the raw frame has R + extra missing timestamps in the window.
        let gap = (MAX_ADDED as i64 - 1 + extra) * minute;
        ts.push(last + gap + minute);
        values.push(9.0);
        let mut meta = SeriesMeta::new("s");
        meta.expected_interval_ns = Some(minute);
        let raw = SeriesFrame::with_default_quality(meta, ts, values).unwrap();
        let window = Window::new(day1, last + gap + 2 * minute);
        (raw, window)
    };
    let op = Op::ImputePrecedence {
        steps: vec![Op::ImputeLikeDay { days: 1, same_weekday: false }, Op::ImputeZero {}],
    };
    let (raw, window) = build(0);
    let out = repair(&raw, window, &op).unwrap();
    assert_eq!(out.lineage.count(Action::Added), MAX_ADDED);
    let (raw, window) = build(1);
    assert!(repair(&raw, window, &op).is_err());
}

#[test]
fn impute_zero_counts_only_the_timestamps_it_adds() {
    // One sample in the window, preceded by exactly MAX_ADDED missing timestamps: that is
    // the limit, and the sample the frame already had does not count against it.
    let second = 1_000_000_000i64;
    let at = MAX_ADDED as i64 * second;
    let mut meta = SeriesMeta::new("s");
    meta.expected_interval_ns = Some(second);
    let raw = SeriesFrame::with_default_quality(meta, vec![at], vec![1.0]).unwrap();
    let window = Window::new(0, at + second);
    let out = repair(&raw, window, &Op::ImputeZero {}).unwrap();
    assert_eq!((out.lineage.count(Action::Added), out.frame.len()), (MAX_ADDED, MAX_ADDED + 1));
    assert_eq!(out.frame.ts[0], 0);
}

#[test]
fn impute_precedence_applies_the_steps_in_order() {
    // Hourly on 1–5 March 2024: hour 1 of 2 March is a hole (a short gap, linear's), hours
    // 5 to 8 of 2 March are missing (too long for linear, like-day's).
    let days = [(2024, 3, 1), (2024, 3, 2), (2024, 3, 3), (2024, 3, 4), (2024, 3, 5)];
    let mut raw = days_hourly(&days, 0.0);
    for (i, _) in days.iter().enumerate() {
        let base = i as f64;
        for hour in 0..24usize {
            let at = i * 24 + hour;
            raw.values[at] += 100.0 * base;
        }
    }
    let day = crate::time::days_from_civil(2024, 3, 2) * NS_PER_DAY;
    let at_hour = |h: i64| raw.ts.iter().position(|&t| t == day + h * NS_PER_HOUR).unwrap();
    let removed: Vec<usize> = [5, 6, 7, 8].iter().map(|&h| at_hour(h)).collect();
    raw.values[at_hour(1)] = NAN;
    for i in removed.into_iter().rev() {
        raw.ts.remove(i);
        raw.values.remove(i);
        raw.quality.remove(i);
    }
    let op = Op::ImputePrecedence {
        steps: vec![
            Op::ImputeLinear { max_gap_ns: Some(2 * NS_PER_HOUR) },
            Op::ImputeLikeDay { days: 1, same_weekday: false },
            Op::ImputeZero {},
        ],
    };
    let out = repair(&raw, Window::new(day, day + NS_PER_DAY), &op).unwrap();
    assert_eq!(out.method, "impute.precedence");
    // Linear filled hour 1 (between hours 0 and 2 of 2 March) but could not bridge the
    // 5-hour gap; like-day took the four missing hours from 1 and 3 March (mean of 0 + h and
    // 200 + h); zero had nothing left.
    assert_eq!(
        out.steps,
        vec![
            StepFill { method: "impute.linear", filled: 1 },
            StepFill { method: "impute.like_day", filled: 4 },
            StepFill { method: "impute.zero", filled: 0 },
        ]
    );
    assert_eq!(out.unrepaired, 0);
    assert_eq!(out.lineage.len(), 5);
    assert!(out.lineage.quality_after.iter().all(|q| *q == Some(E)));
    assert_eq!(out.lineage.after[0], 101.0);
    assert_eq!(out.lineage.after[1..], [105.0, 106.0, 107.0, 108.0]);
    assert_eq!(Lineage::diff(&raw, &out.frame), out.lineage);
}

#[test]
fn a_precedence_step_never_builds_on_what_an_earlier_step_wrote() {
    // Hourly on 1, 2, 3, 5 and 6 March 2024 (4 March missing entirely). Hour 12 of 3 March
    // is a hole that linear fills with 212; like-day then fills 4 March hour 12, which lies
    // one day from that estimate and one day from 5 March's usable 312. "Never estimate from
    // estimates": only 5 March counts, so the value is 312, not their mean 262. The other
    // hours of 4 March average 3 and 5 March.
    let days = [(2024, 3, 1), (2024, 3, 2), (2024, 3, 3), (2024, 3, 5), (2024, 3, 6)];
    let mut raw = days_hourly(&days, 0.0);
    for i in 0..5 {
        for hour in 0..24 {
            raw.values[i * 24 + hour] += 100.0 * i as f64;
        }
    }
    let day = |m, d| crate::time::days_from_civil(2024, m, d) * NS_PER_DAY;
    let hole = raw.ts.iter().position(|&t| t == day(3, 3) + 12 * NS_PER_HOUR).unwrap();
    raw.values[hole] = NAN;
    let op = Op::ImputePrecedence {
        steps: vec![
            Op::ImputeLinear { max_gap_ns: Some(2 * NS_PER_HOUR) },
            Op::ImputeLikeDay { days: 1, same_weekday: false },
            Op::ImputeZero {},
        ],
    };
    let out = repair(&raw, Window::new(day(3, 3), day(3, 5)), &op).unwrap();
    let at = |t: i64| {
        let i = out.frame.ts.iter().position(|&u| u == t).unwrap();
        out.frame.values[i]
    };
    assert_eq!(at(day(3, 3) + 12 * NS_PER_HOUR), 212.0);
    assert_eq!(at(day(3, 4) + 12 * NS_PER_HOUR), 312.0);
    assert_eq!(at(day(3, 4)), 250.0);
    assert_eq!(
        out.steps,
        vec![
            StepFill { method: "impute.linear", filled: 1 },
            StepFill { method: "impute.like_day", filled: 24 },
            StepFill { method: "impute.zero", filled: 0 },
        ]
    );
    assert_eq!(out.unrepaired, 0);
}

#[test]
fn invalid_precedence_steps_are_errors() {
    let raw = frame(&[1.0, 2.0, 3.0]);
    assert!(repair(&raw, w(0, 3), &Op::ImputePrecedence { steps: vec![] }).is_err());
    assert!(repair(&raw, w(0, 3), &Op::ImputePrecedence { steps: vec![Op::Mask {}] }).is_err());
    assert!(repair(
        &raw,
        w(0, 3),
        &Op::ImputePrecedence { steps: vec![Op::ImputePrecedence { steps: vec![Op::ImputeZero {}] }] }
    )
    .is_err());
    let too_many: Vec<Op> = (0..MAX_STEPS + 1).map(|_| Op::ImputeZero {}).collect();
    assert!(repair(&raw, w(0, 3), &Op::ImputePrecedence { steps: too_many }).is_err());
}

#[test]
fn align_resample_rebuilds_whole_bins() {
    // Samples at odd seconds, on a five-minute grid; the window covers minutes 5 to 20.
    let s = NS_PER_MIN / 60;
    let ts = vec![0, 4 * MIN, 5 * MIN + 7 * s, 7 * MIN, 9 * MIN, 10 * MIN, 16 * MIN, 17 * MIN, 21 * MIN];
    let values = vec![1.0, 2.0, 10.0, 20.0, 30.0, 5.0, 8.0, NAN, 9.0];
    let mut raw = SeriesFrame::with_default_quality(SeriesMeta::new("s"), ts, values).unwrap();
    raw.quality[6] = B;
    let out = repair(&raw, w(5, 20), &Op::AlignResample { grid_ns: 5 * MIN }).unwrap();
    assert_eq!(out.frame.ts, [0, 4, 5, 10, 15, 21].map(|t| t * MIN));
    // Bin 5: the mean of three; bin 10: one sample on the grid, kept; bin 15: nothing usable.
    assert_eq!(shown(&out.frame.values), shown(&[1.0, 2.0, 20.0, 5.0, NAN, 9.0]));
    assert_eq!(out.frame.quality, vec![G, G, G, G, B, G]);
    assert_eq!((out.lineage.count(Action::Removed), out.lineage.count(Action::Added)), (5, 2));
    // A window that cuts a bin leaves that bin's samples alone.
    let cut = repair(&raw, w(6, 20), &Op::AlignResample { grid_ns: 5 * MIN }).unwrap();
    assert_eq!(cut.frame.ts[2..6], [5 * MIN + 7 * s, 7 * MIN, 9 * MIN, 10 * MIN]);
    // An estimated sample makes its bin estimated.
    raw.quality[3] = E;
    let est = repair(&raw, w(5, 20), &Op::AlignResample { grid_ns: 5 * MIN }).unwrap();
    assert_eq!(est.frame.quality[2], E);
    assert!(repair(&raw, w(5, 20), &Op::AlignResample { grid_ns: 0 }).is_err());
}

#[test]
fn transform_affine_scales_and_shifts() {
    let mut raw = frame(&[1.0, 2.0, NAN, 4.0]);
    raw.quality[1] = Quality::Uncertain;
    let out = repair(&raw, w(1, 4), &Op::TransformAffine { scale: 1000.0, offset: -5.0 }).unwrap();
    assert_eq!(shown(&out.frame.values), shown(&[1.0, 1995.0, NAN, 3995.0]));
    assert_eq!(out.frame.quality, raw.quality);
    assert_eq!(out.lineage.len(), 2);
    let same = repair(&raw, w(0, 4), &Op::TransformAffine { scale: 1.0, offset: 0.0 }).unwrap();
    assert!(same.lineage.is_empty());
    for (scale, offset) in [(0.0, 1.0), (NAN, 0.0), (1.0, f64::INFINITY)] {
        assert!(repair(&raw, w(0, 4), &Op::TransformAffine { scale, offset }).is_err());
    }
}

#[test]
fn lineage_reverts_and_serialises() {
    let raw = at(&[0, 1, 1, 2, 5], &[1.0, 2.0, 3.0, NAN, 9.0]);
    let out = repair(&raw, w(0, 6), &Op::ImputeLinear { max_gap_ns: None }).unwrap();
    assert_eq!(canonical(&out.lineage.revert(&out.frame).unwrap()), canonical(&raw));
    let batch = out.lineage.to_record_batch().unwrap();
    assert_eq!(batch.num_rows(), out.lineage.len());
    let names: Vec<_> = batch.schema().fields().iter().map(|f| f.name().clone()).collect();
    assert_eq!(names, ["ts", "action", "before", "after", "quality_before", "quality_after"]);
    // An added sample has no value and no quality before.
    let added = out.lineage.action.iter().position(|a| *a == Action::Added).unwrap();
    assert!(
        batch.column(2).is_null(added) && batch.column(4).is_null(added) && !batch.column(5).is_null(added)
    );
    // A lineage that does not belong to the frame is refused.
    assert!(out.lineage.revert(&raw).is_err());
    assert_eq!(Lineage::diff(&raw, &raw), Lineage::default());
}

#[test]
fn operations_read_from_json_and_name_their_method() {
    let ops: Vec<Op> = serde_json::from_str(
        r#"[{"method": "mask"}, {"method": "clamp", "max": 5}, {"method": "dedupe"},
            {"method": "impute.linear"}, {"method": "impute.like_day"},
            {"method": "impute.seasonal"}, {"method": "impute.kalman"},
            {"method": "impute.zero"}, {"method": "impute.previous_year"},
            {"method": "impute.precedence", "steps": [{"method": "impute.zero"}]},
            {"method": "align.resample", "grid_ns": 60}, {"method": "transform.affine", "offset": 2}]"#,
    )
    .unwrap();
    assert_eq!(ops.iter().map(Op::method).collect::<Vec<_>>(), METHODS);
    assert_eq!(ops[1], Op::Clamp { min: None, max: Some(5.0) });
    assert_eq!(ops[2], Op::Dedupe { keep: Keep::First });
    assert_eq!(ops[4], Op::ImputeLikeDay { days: 4, same_weekday: false });
    assert_eq!(ops[5], Op::ImputeSeasonal { period_ns: NS_PER_DAY, cycles: 7, max_gap_ns: None });
    assert_eq!(ops[6], Op::ImputeKalman { period_ns: NS_PER_DAY, cycles: 7 });
    assert_eq!(ops[9], Op::ImputePrecedence { steps: vec![Op::ImputeZero {}] });
    assert_eq!(ops[11], Op::TransformAffine { scale: 1.0, offset: 2.0 });
    assert_eq!(serde_json::to_string(&ops[3]).unwrap(), r#"{"method":"impute.linear","max_gap_ns":null}"#);
    assert_eq!(
        serde_json::to_string(&ops[6]).unwrap(),
        r#"{"method":"impute.kalman","period_ns":86400000000000,"cycles":7}"#
    );
    assert!(serde_json::from_str::<Op>(r#"{"method": "impute.kriging"}"#).is_err());
    assert!(serde_json::from_str::<Op>(r#"{"method": "align.resample"}"#).is_err());
    assert!(serde_json::from_str::<Op>(r#"{"method": "impute.zero", "max_gap_ns": 5}"#).is_err());
}

#[test]
fn invalid_frames_and_windows_are_errors() {
    let raw = frame(&[1.0, 2.0]);
    assert!(repair(&raw, w(1, 1), &Op::Mask {}).is_err());
    assert!(repair(&raw, w(2, 1), &Op::Mask {}).is_err());
    let unsorted = at(&[1, 0], &[1.0, 2.0]);
    assert!(repair(&unsorted, w(0, 2), &Op::Mask {}).is_err());
    // An empty frame and a window without samples are fine.
    let empty = frame(&[]);
    assert!(repair(&empty, w(0, 5), &Op::Mask {}).unwrap().lineage.is_empty());
    assert!(repair(&raw, w(5, 9), &Op::Mask {}).unwrap().lineage.is_empty());
}

#[test]
fn an_imputer_refuses_to_add_samples_without_end() {
    // Two samples a century apart on a one-second rhythm.
    let mut raw = at(&[0, 1, 2], &[1.0, 2.0, 3.0]);
    raw.ts.push(100 * 365 * NS_PER_DAY);
    raw.values.push(4.0);
    raw.quality.push(G);
    raw.meta.expected_interval_ns = Some(1_000_000_000);
    let all = Window::new(0, i64::MAX);
    assert!(repair(&raw, all, &Op::ImputeLinear { max_gap_ns: None }).is_err());
}

#[test]
fn a_gap_nothing_can_be_estimated_in_costs_nothing() {
    // Two samples 6 000 001 seconds apart on a one-second rhythm, and a limit of one second:
    // nothing can be added, so the frame comes back with every missing second counted.
    let second = 1_000_000_000;
    let mut raw =
        SeriesFrame::with_default_quality(SeriesMeta::new("s"), vec![0, 6_000_001 * second], vec![1.0, 2.0])
            .unwrap();
    raw.meta.expected_interval_ns = Some(second);
    let all = Window::new(0, i64::MAX);
    let out = repair(&raw, all, &Op::ImputeLinear { max_gap_ns: Some(second) }).unwrap();
    assert_eq!((out.unrepaired, out.lineage.len(), out.frame.len()), (6_000_000, 0, 2));
    // Like-day with 60 days each way finds a reference for 120 of those seconds only: the
    // same second 1 to 60 days after the first sample and before the last.
    let out = repair(&raw, all, &Op::ImputeLikeDay { days: 60, same_weekday: false }).unwrap();
    assert_eq!((out.lineage.len(), out.unrepaired), (120, 6_000_000 - 120));
    assert_eq!(out.lineage.ts[0], NS_PER_DAY);
    assert_eq!(out.lineage.after[0], 1.0);
    assert_eq!(*out.lineage.ts.last().unwrap(), 6_000_001 * second - NS_PER_DAY);
    // Like-day reaches one day from each end of a gap of 400 days; the middle is skipped.
    let minute = MIN;
    let before: Vec<i64> = (0..2 * 24 * 60).map(|i| i * minute).collect();
    let after: Vec<i64> = (0..2 * 24 * 60).map(|i| 402 * NS_PER_DAY + i * minute).collect();
    let ts: Vec<i64> = before.iter().chain(&after).copied().collect();
    let values = vec![5.0; ts.len()];
    let raw = SeriesFrame::with_default_quality(SeriesMeta::new("s"), ts, values).unwrap();
    let out = repair(&raw, all, &Op::ImputeLikeDay { days: 1, same_weekday: false }).unwrap();
    let missing = (400 * 24 * 60 + 1 - 1) as usize;
    assert_eq!(out.unrepaired + out.lineage.len(), missing);
    // One day at each end has the day beside it to take from.
    assert_eq!(out.lineage.len(), 2 * 24 * 60);
    assert!(out.lineage.after.iter().all(|v| *v == 5.0));
}

#[test]
fn timestamps_at_the_ends_of_the_range_stay_inside_the_window() {
    // The samples are the whole range of i64 apart; the first missing timestamp inside the
    // window must not be computed with arithmetic that saturates.
    let mut raw =
        SeriesFrame::with_default_quality(SeriesMeta::new("s"), vec![i64::MIN, i64::MAX], vec![0.0, 1.0])
            .unwrap();
    raw.meta.expected_interval_ns = Some(4);
    let out = repair(&raw, Window::new(0, 4), &Op::ImputeLinear { max_gap_ns: None }).unwrap();
    assert_eq!((out.lineage.ts.clone(), out.lineage.count(Action::Added)), (vec![0], 1));
    assert!((out.lineage.after[0] - 0.5).abs() < 1e-9);
    let out = repair(&raw, Window::new(-9, 9), &Op::ImputeLinear { max_gap_ns: None }).unwrap();
    assert_eq!(out.lineage.ts, vec![-8, -4, 0, 4, 8]);
}

#[test]
fn what_an_imputer_calls_fillable_it_fills() {
    // Linear between the two largest values of opposite sign: their difference is not a
    // number, the line between them is.
    let mut raw = at(&[0, 4], &[-f64::MAX, f64::MAX]);
    raw.meta.expected_interval_ns = Some(MIN);
    let out = repair(&raw, w(0, 5), &Op::ImputeLinear { max_gap_ns: None }).unwrap();
    let expected = [-f64::MAX / 2.0, 0.0, f64::MAX / 2.0];
    assert_eq!(out.lineage.after.len(), 3);
    for (got, want) in out.lineage.after.iter().zip(expected) {
        assert!(got.is_finite() && (got - want).abs() <= f64::MAX * 1e-12, "{got} for {want}");
    }
    assert_eq!(out.unrepaired, 0);
    // The same on a rhythm of one nanosecond over a day stops at the limit, it does not walk
    // the day without adding anything.
    let mut day = SeriesFrame::with_default_quality(
        SeriesMeta::new("s"),
        vec![0, NS_PER_DAY],
        vec![-f64::MAX, f64::MAX],
    )
    .unwrap();
    day.meta.expected_interval_ns = Some(1);
    assert!(repair(&day, Window::new(0, NS_PER_DAY), &Op::ImputeLinear { max_gap_ns: None }).is_err());
    // Like-day of huge values: the mean of the references is a number too.
    let hour = NS_PER_HOUR;
    let mut ts: Vec<i64> = (0..72).map(|h| h * hour).collect();
    ts.remove(30);
    let values = vec![f64::MAX; 71];
    let raw = SeriesFrame::with_default_quality(SeriesMeta::new("s"), ts, values).unwrap();
    let out =
        repair(&raw, Window::new(0, 72 * hour), &Op::ImputeLikeDay { days: 1, same_weekday: false }).unwrap();
    assert_eq!(
        (out.lineage.ts.clone(), out.lineage.after.clone(), out.unrepaired),
        (vec![30 * hour], vec![f64::MAX], 0)
    );
    // Three references: three thirds of the largest value round past it, the mean does not.
    for huge in [f64::MAX, -f64::MAX] {
        let mut ts: Vec<i64> = (0..96).map(|h| h * hour).collect();
        ts.remove(30);
        let raw = SeriesFrame::with_default_quality(SeriesMeta::new("s"), ts, vec![huge; 95]).unwrap();
        let out =
            repair(&raw, Window::new(0, 96 * hour), &Op::ImputeLikeDay { days: 2, same_weekday: false })
                .unwrap();
        assert_eq!(
            (out.lineage.ts.clone(), out.lineage.after.clone(), out.unrepaired),
            (vec![30 * hour], vec![huge], 0)
        );
    }
}

#[test]
fn a_reference_day_beyond_the_last_timestamp_is_none() {
    // Samples two days before the end of time and at it, on a rhythm of one nanosecond. In
    // the last day, the day before has no sample and the day after does not exist: nothing
    // can be estimated, and that is known without walking the day.
    let (end, day) = (i64::MAX, NS_PER_DAY);
    let mut raw =
        SeriesFrame::with_default_quality(SeriesMeta::new("s"), vec![end - 2 * day, end], vec![1.0, 2.0])
            .unwrap();
    raw.meta.expected_interval_ns = Some(1);
    let window = Window::new(end - day + 1, end);
    let out = repair(&raw, window, &Op::ImputeLikeDay { days: 1, same_weekday: false }).unwrap();
    assert_eq!((out.lineage.len(), out.unrepaired), (0, (day - 1) as usize));
    // The same at the start of time.
    let start = i64::MIN;
    let mut raw =
        SeriesFrame::with_default_quality(SeriesMeta::new("s"), vec![start, start + 2 * day], vec![1.0, 2.0])
            .unwrap();
    raw.meta.expected_interval_ns = Some(1);
    let window = Window::new(start + 1, start + day);
    let out = repair(&raw, window, &Op::ImputeLikeDay { days: 1, same_weekday: false }).unwrap();
    assert_eq!((out.lineage.len(), out.unrepaired), (0, (day - 1) as usize));
}

#[test]
fn many_samples_on_one_timestamp_are_matched_in_one_pass() {
    // 40 000 samples share a timestamp, with NaN and both zeros among them.
    let n = 40_000;
    let mut values: Vec<f64> = (0..n).map(|i| f64::from(i % 1000)).collect();
    values[7] = NAN;
    values[8] = -0.0;
    let raw = SeriesFrame::with_default_quality(SeriesMeta::new("s"), vec![MIN; n as usize], values).unwrap();
    let out = repair(&raw, w(0, 5), &Op::Dedupe { keep: Keep::Last }).unwrap();
    assert_eq!((out.frame.len(), out.lineage.count(Action::Removed)), (1, n as usize - 1));
    assert_eq!(canonical(&out.lineage.revert(&out.frame).unwrap()), canonical(&raw));
    // Every sample changes: nothing matches, and the pairs keep the order of the frame.
    let scaled = repair(&raw, w(0, 5), &Op::TransformAffine { scale: 1.0, offset: 0.5 }).unwrap();
    assert_eq!(scaled.lineage.count(Action::Changed), n as usize - 1);
    assert_eq!((scaled.lineage.before[0], scaled.lineage.after[0]), (0.0, 0.5));
    assert_eq!(canonical(&scaled.lineage.revert(&scaled.frame).unwrap()), canonical(&raw));
}

#[test]
fn impute_seasonal_fills_from_the_same_phase_of_other_days() {
    // Five days, hourly, the hour of the day: the cycle is the whole signal. Day 2 misses
    // hours 5 to 7; on day 3, hour 10 is a bad sample.
    let hour = NS_PER_HOUR;
    let (mut ts, mut values, mut quality) = (Vec::new(), Vec::new(), Vec::new());
    for h in 0..5 * 24 {
        let (day, of_day) = (h / 24, h % 24);
        if day == 2 && (5..=7).contains(&of_day) {
            continue;
        }
        ts.push(h * hour);
        values.push(of_day as f64);
        quality.push(if day == 3 && of_day == 10 { B } else { G });
    }
    let raw = SeriesFrame::new(SeriesMeta::new("s"), ts, values, quality).unwrap();
    let window = Window::new(2 * NS_PER_DAY, 4 * NS_PER_DAY);
    let op = Op::ImputeSeasonal { period_ns: NS_PER_DAY, cycles: 2, max_gap_ns: None };
    let out = repair(&raw, window, &op).unwrap();
    let got: Vec<(i64, Action, f64)> = (0..out.lineage.len())
        .map(|i| (out.lineage.ts[i] / hour, out.lineage.action[i], out.lineage.after[i]))
        .collect();
    assert_eq!(
        got,
        vec![
            (2 * 24 + 5, Action::Added, 5.0),
            (2 * 24 + 6, Action::Added, 6.0),
            (2 * 24 + 7, Action::Added, 7.0),
            (3 * 24 + 10, Action::Changed, 10.0)
        ]
    );
    assert_eq!((out.frame.len(), out.unrepaired), (5 * 24, 0));
    assert!(out.lineage.quality_after.iter().all(|q| *q == Some(E)));
    assert_eq!(out.method, "impute.seasonal");
}

#[test]
fn impute_seasonal_corrects_the_level_of_a_trend() {
    // Five days, hourly: the hour of the day plus ten per day, so the value rises by 240 a
    // day. The last day misses hours 5 to 7, and every reference of those phases lies two and
    // three days before it: the seasonal index alone is 15 too low, the level line is not.
    let hour = NS_PER_HOUR;
    let (mut ts, mut values) = (Vec::new(), Vec::new());
    for h in 0..5 * 24 {
        let (day, of_day) = (h / 24, h % 24);
        if day == 4 && (5..=7).contains(&of_day) {
            continue;
        }
        ts.push(h * hour);
        values.push(of_day as f64 + 10.0 * day as f64);
    }
    let raw = SeriesFrame::with_default_quality(SeriesMeta::new("s"), ts, values).unwrap();
    let window = Window::new(4 * NS_PER_DAY, 5 * NS_PER_DAY);
    let out =
        repair(&raw, window, &Op::ImputeSeasonal { period_ns: NS_PER_DAY, cycles: 2, max_gap_ns: None })
            .unwrap();
    assert_eq!(out.lineage.after, vec![45.0, 46.0, 47.0]);
    assert_eq!(out.unrepaired, 0);
}

#[test]
fn impute_seasonal_and_kalman_recover_an_injected_gap_within_five_percent() {
    // Fourteen hourly days of a daily cycle with a trend and a little noise; day 7 misses its
    // first thirteen hours.
    let hour = NS_PER_HOUR;
    let clean = |h: i64| {
        100.0 + 30.0 * (2.0 * std::f64::consts::PI * h as f64 / 24.0).sin() + 2.0 * (h as f64 / 24.0)
    };
    let noisy = |h: i64| clean(h) + 0.5 * (2.3 * h as f64 + 1.0).sin();
    let (mut ts, mut values) = (Vec::new(), Vec::new());
    for h in 0..14 * 24 {
        if (7 * 24..7 * 24 + 13).contains(&h) {
            continue;
        }
        ts.push(h * hour);
        values.push(noisy(h));
    }
    let raw = SeriesFrame::with_default_quality(SeriesMeta::new("s"), ts, values).unwrap();
    let window = Window::new(7 * NS_PER_DAY, 7 * NS_PER_DAY + 13 * hour);
    let (least, most) = (0..14 * 24)
        .map(clean)
        .fold((f64::INFINITY, f64::NEG_INFINITY), |(lo, hi), v| (lo.min(v), hi.max(v)));
    let range = most - least;
    for op in [
        Op::ImputeSeasonal { period_ns: NS_PER_DAY, cycles: 7, max_gap_ns: None },
        Op::ImputeKalman { period_ns: NS_PER_DAY, cycles: 7 },
    ] {
        let method = op.method();
        let out = repair(&raw, window, &op).unwrap();
        assert_eq!(
            (out.lineage.count(Action::Added), out.lineage.count(Action::Changed)),
            (13, 0),
            "{method}"
        );
        assert_eq!(out.unrepaired, 0, "{method}");
        let squares: f64 = (0..out.lineage.len())
            .map(|i| out.lineage.after[i] - clean(out.lineage.ts[i] / hour))
            .map(|e| e * e)
            .sum();
        let rmse = (squares / 13.0).sqrt();
        assert!(rmse <= 0.05 * range, "{method}: RMSE {rmse} above 5 % of the range {range}");
        assert!(out.lineage.quality_after.iter().all(|q| *q == Some(E)), "{method}");
    }
}

#[test]
fn impute_kalman_smooths_the_level_of_a_noisy_series() {
    // Five days, hourly, at 50 with a noise that does not repeat with the day. Day 2 misses
    // hours 5 to 10: the smoother keeps the estimates closer to the level than the seasonal
    // index of the phase alone, which carries the noise of the reference days.
    let hour = NS_PER_HOUR;
    let noise = |h: i64| 0.5 * (2.3 * h as f64 + 1.0).sin();
    let (mut ts, mut values) = (Vec::new(), Vec::new());
    for h in 0..5 * 24 {
        let (day, of_day) = (h / 24, h % 24);
        if day == 2 && (5..=10).contains(&of_day) {
            continue;
        }
        ts.push(h * hour);
        values.push(50.0 + noise(h));
    }
    let raw = SeriesFrame::with_default_quality(SeriesMeta::new("s"), ts, values).unwrap();
    let window = Window::new(2 * NS_PER_DAY, 3 * NS_PER_DAY);
    let kalman = repair(&raw, window, &Op::ImputeKalman { period_ns: NS_PER_DAY, cycles: 2 }).unwrap();
    assert_eq!((kalman.lineage.count(Action::Added), kalman.unrepaired), (6, 0));
    assert!(kalman.lineage.after.iter().all(|v| (v - 50.0).abs() <= 0.3), "{:?}", kalman.lineage.after);
    // Without an observation (no reference at any phase) nothing is estimated and every hole
    // is counted; a frame without a sampling interval is an error.
    let alone = SeriesFrame::with_default_quality(
        SeriesMeta::new("s"),
        vec![0, hour, 2 * hour],
        vec![50.0, NAN, NAN],
    )
    .unwrap();
    let none =
        repair(&alone, Window::new(hour, 3 * hour), &Op::ImputeKalman { period_ns: NS_PER_DAY, cycles: 1 })
            .unwrap();
    assert_eq!((none.lineage.len(), none.unrepaired), (0, 2));
    let lone = SeriesFrame::with_default_quality(SeriesMeta::new("s"), vec![0], vec![NAN]).unwrap();
    assert!(
        repair(&lone, Window::new(0, hour), &Op::ImputeKalman { period_ns: NS_PER_DAY, cycles: 1 }).is_err()
    );
}

#[test]
fn seasonal_and_kalman_refuse_parameters_they_cannot_use() {
    let hour = NS_PER_HOUR;
    let raw = SeriesFrame::with_default_quality(
        SeriesMeta::new("s"),
        (0..48).map(|h| h * hour).collect::<Vec<_>>(),
        vec![0.0; 48],
    )
    .unwrap();
    let window = Window::new(0, 2 * NS_PER_DAY);
    let ops = [
        Op::ImputeSeasonal { period_ns: 90 * MIN, cycles: 1, max_gap_ns: None },
        Op::ImputeSeasonal { period_ns: hour, cycles: 1, max_gap_ns: None },
        Op::ImputeSeasonal { period_ns: NS_PER_DAY, cycles: 0, max_gap_ns: None },
        Op::ImputeSeasonal { period_ns: NS_PER_DAY, cycles: 61, max_gap_ns: None },
        Op::ImputeSeasonal { period_ns: NS_PER_DAY, cycles: 1, max_gap_ns: Some(0) },
        Op::ImputeKalman { period_ns: 90 * MIN, cycles: 1 },
        Op::ImputeKalman { period_ns: hour, cycles: 1 },
        Op::ImputeKalman { period_ns: NS_PER_DAY, cycles: 0 },
        Op::ImputeKalman { period_ns: NS_PER_DAY, cycles: 61 },
    ];
    for op in ops {
        assert!(repair(&raw, window, &op).is_err(), "{} {:?}", op.method(), op);
    }
    // A frame without a sampling interval: the seasonal index has no phase to look at.
    let lone = at(&[0], &[1.0]);
    assert!(repair(
        &lone,
        w(0, 1),
        &Op::ImputeSeasonal { period_ns: NS_PER_DAY, cycles: 1, max_gap_ns: None }
    )
    .is_err());
    // A window of more than 500 000 grid positions; exactly 500 000 works, and so does an
    // empty frame within the limit.
    let wide = Window::new(0, 500_001 * hour);
    assert!(repair(&raw, wide, &Op::ImputeKalman { period_ns: NS_PER_DAY, cycles: 7 }).is_err());
    let op = Op::ImputeKalman { period_ns: NS_PER_DAY, cycles: 7 };
    assert!(repair(&raw, Window::new(0, 500_000 * hour), &op).is_ok());
    let mut meta = SeriesMeta::new("s");
    meta.expected_interval_ns = Some(hour);
    let empty = SeriesFrame::with_default_quality(meta, vec![], vec![]).unwrap();
    assert!(repair(&empty, wide, &op).is_err());
}

#[test]
fn impute_seasonal_draws_the_level_line_only_within_max_gap_ns() {
    // The trend of `impute_seasonal_corrects_the_level_of_a_trend`: the usable samples around
    // the gap at 05:00 to 07:00 are 04:00 and 08:00, four hours apart.
    let hour = NS_PER_HOUR;
    let (mut ts, mut values) = (Vec::new(), Vec::new());
    for h in 0..5 * 24 {
        let (day, of_day) = (h / 24, h % 24);
        if day == 4 && (5..=7).contains(&of_day) {
            continue;
        }
        ts.push(h * hour);
        values.push(of_day as f64 + 10.0 * day as f64);
    }
    let raw = SeriesFrame::with_default_quality(SeriesMeta::new("s"), ts, values).unwrap();
    let window = Window::new(4 * NS_PER_DAY, 5 * NS_PER_DAY);
    let run = |max_gap_ns| {
        repair(&raw, window, &Op::ImputeSeasonal { period_ns: NS_PER_DAY, cycles: 2, max_gap_ns }).unwrap()
    };
    assert_eq!(run(Some(4 * hour)).lineage.after, vec![45.0, 46.0, 47.0]);
    // Too far apart: the seasonal index alone — the mean of day 2's and day 3's value at that
    // hour, 30, 31 and 32.
    assert_eq!(run(Some(3 * hour)).lineage.after, vec![30.0, 31.0, 32.0]);
    assert_eq!(run(None).lineage.after, vec![45.0, 46.0, 47.0]);
}

#[test]
fn impute_kalman_keeps_huge_residuals_finite() {
    // Hourly, four days: a daily cycle of 1 with day 2 shifted by a quarter, and a gap on day
    // 2; the same shape at 1e160. The model works on the residuals divided by their largest
    // magnitude, so the estimates are those of the small series times 1e160.
    let hour = NS_PER_HOUR;
    let shape = |h: i64| {
        let (day, of_day) = (h / 24, h % 24);
        1.0 + 0.5 * (2.0 * std::f64::consts::PI * of_day as f64 / 24.0).sin()
            + if day == 2 { 0.25 } else { 0.0 }
    };
    let build = |unit: f64| {
        let (mut ts, mut values) = (Vec::new(), Vec::new());
        for h in 0..4 * 24 {
            let (day, of_day) = (h / 24, h % 24);
            if day == 2 && (5..=7).contains(&of_day) {
                continue;
            }
            ts.push(h * hour);
            values.push(unit * shape(h));
        }
        SeriesFrame::with_default_quality(SeriesMeta::new("s"), ts, values).unwrap()
    };
    let window = Window::new(2 * NS_PER_DAY, 3 * NS_PER_DAY);
    let op = Op::ImputeKalman { period_ns: NS_PER_DAY, cycles: 2 };
    let small = repair(&build(1.0), window, &op).unwrap();
    let huge = repair(&build(1e160), window, &op).unwrap();
    assert_eq!((small.lineage.len(), huge.lineage.len()), (3, 3));
    for (x, y) in small.lineage.after.iter().zip(&huge.lineage.after) {
        assert!(y.is_finite(), "{y}");
        assert!((y / 1e160 - x).abs() <= 1e-9 * x.abs(), "{x} at 1 against {y} at 1e160");
    }
}

#[test]
fn seasonal_and_kalman_are_steps_of_a_precedence() {
    // A daily cycle with a gap of four hours: a precedence of the operation and `zero` behind
    // it fills exactly as the operation alone does, and `zero` finds nothing left.
    let hour = NS_PER_HOUR;
    let (mut ts, mut values) = (Vec::new(), Vec::new());
    for h in 0..5 * 24 {
        let (day, of_day) = (h / 24, h % 24);
        if day == 2 && (5..=8).contains(&of_day) {
            continue;
        }
        ts.push(h * hour);
        values.push(of_day as f64);
    }
    let raw = SeriesFrame::with_default_quality(SeriesMeta::new("s"), ts, values).unwrap();
    let window = Window::new(2 * NS_PER_DAY, 3 * NS_PER_DAY);
    for op in [
        Op::ImputeSeasonal { period_ns: NS_PER_DAY, cycles: 2, max_gap_ns: None },
        Op::ImputeKalman { period_ns: NS_PER_DAY, cycles: 2 },
    ] {
        let alone = repair(&raw, window, &op).unwrap();
        assert_eq!(alone.lineage.count(Action::Added), 4);
        let steps = Op::ImputePrecedence { steps: vec![op.clone(), Op::ImputeZero {}] };
        let out = repair(&raw, window, &steps).unwrap();
        assert_eq!(out.frame.values, alone.frame.values, "{}", op.method());
        assert_eq!(out.unrepaired, alone.unrepaired);
        assert_eq!(
            out.steps,
            vec![
                StepFill { method: op.method(), filled: alone.lineage.len() },
                StepFill { method: "impute.zero", filled: 0 }
            ]
        );
    }
}

fn any_op() -> impl Strategy<Value = Op> {
    prop_oneof![
        Just(Op::Mask {}),
        (-50.0..50.0f64, 0.0..60.0f64)
            .prop_map(|(min, width)| Op::Clamp { min: Some(min), max: Some(min + width) }),
        prop_oneof![Just(Keep::First), Just(Keep::Last), Just(Keep::Mean)]
            .prop_map(|keep| Op::Dedupe { keep }),
        proptest::option::of(1..20i64).prop_map(|g| Op::ImputeLinear { max_gap_ns: g.map(|m| m * MIN) }),
        (1..4usize, any::<bool>()).prop_map(|(days, same_weekday)| Op::ImputeLikeDay { days, same_weekday }),
        (1..3i64, 1..3usize).prop_map(|(days, cycles)| Op::ImputeSeasonal {
            period_ns: days * NS_PER_DAY,
            cycles,
            max_gap_ns: None
        }),
        (1..3i64, 1..3usize)
            .prop_map(|(days, cycles)| Op::ImputeKalman { period_ns: days * NS_PER_DAY, cycles }),
        Just(Op::ImputeZero {}),
        (1..3usize).prop_map(|years| Op::ImputePreviousYear { years }),
        (any::<bool>(), any::<bool>()).prop_map(|(linear, like_day)| Op::ImputePrecedence {
            steps: vec![
                if linear {
                    Op::ImputeLinear { max_gap_ns: Some(2 * MIN) }
                } else {
                    Op::ImputePreviousYear { years: 1 }
                },
                if like_day { Op::ImputeLikeDay { days: 2, same_weekday: false } } else { Op::ImputeZero {} },
            ]
        }),
        (1..10i64).prop_map(|m| Op::AlignResample { grid_ns: m * MIN }),
        (-3.0..3.0f64, -10.0..10.0f64).prop_map(|(scale, offset)| Op::TransformAffine {
            scale: if scale == 0.0 { 1.0 } else { scale },
            offset
        }),
    ]
}

/// A sorted frame on a one-minute rhythm with repeated timestamps, gaps, NaN and every quality.
fn any_frame() -> impl Strategy<Value = SeriesFrame> {
    let step = prop_oneof![4 => Just(1i64), 1 => Just(0i64), 1 => 2..6i64, 1 => Just(24 * 60i64)];
    // Some samples sit off the rhythm by about half an interval, so a reference a day away
    // can be just inside, on and just outside the tolerance.
    let half = MIN / 2;
    let offset = prop_oneof![
        12 => Just(0i64),
        1 => prop_oneof![Just(half - 1), Just(half), Just(half + 1), Just(1 - half), Just(-half), Just(-half - 1)]
    ];
    let value = prop_oneof![8 => -100.0..100.0f64, 1 => Just(f64::NAN), 1 => Just(0.0)];
    let quality = prop_oneof![6 => Just(G), 1 => Just(Quality::Uncertain), 1 => Just(B), 1 => Just(E)];
    proptest::collection::vec((step, offset, value, quality), 0..120).prop_map(|samples| {
        let mut t = 0i64;
        let (mut ts, mut values, mut qualities) = (Vec::new(), Vec::new(), Vec::new());
        for (step, offset, value, quality) in samples {
            t = t.max(t + step * MIN + offset);
            ts.push(t);
            values.push(value);
            qualities.push(quality);
        }
        let mut meta = SeriesMeta::new("s");
        meta.expected_interval_ns = Some(MIN);
        SeriesFrame::new(meta, ts, values, qualities).unwrap()
    })
}

/// An hourly frame over the last days of February 2026, 2027 and 2028: slots near every hour
/// are kept or left out (some samples sit just inside, on and just outside half an interval),
/// so gaps cover 29 February 2028 and its references a year and two years earlier.
fn leap_frame() -> impl Strategy<Value = SeriesFrame> {
    let half = NS_PER_HOUR / 2;
    let offset = prop_oneof![
        8 => Just(0i64),
        1 => Just(half - 1),
        1 => Just(half),
        1 => Just(1 - half),
        1 => Just(-half),
        1 => Just(20 * NS_PER_MIN),
        1 => Just(-20 * NS_PER_MIN),
    ];
    proptest::collection::vec((any::<bool>(), offset, -100.0..100.0f64), 0..(3 * 5 * 24))
        .prop_map(|slots| {
            let (mut ts, mut values) = (Vec::new(), Vec::new());
            for (i, (keep, off, value)) in slots.into_iter().enumerate() {
                if !keep {
                    continue;
                }
                let year = [2026i64, 2027, 2028][i / 120];
                let t = crate::time::days_from_civil(year, 2, 26) * NS_PER_DAY
                    + (i / 24 % 5) as i64 * NS_PER_DAY
                    + (i % 24) as i64 * NS_PER_HOUR
                    + off;
                if ts.last().is_none_or(|&last| t > last) {
                    ts.push(t);
                    values.push(value);
                }
            }
            let mut meta = SeriesMeta::new("s");
            meta.expected_interval_ns = Some(NS_PER_HOUR);
            SeriesFrame::with_default_quality(meta, ts, values).unwrap()
        })
        .prop_filter("at least two samples", |f: &SeriesFrame| f.len() >= 2)
}

proptest! {
    #![proptest_config(ProptestConfig::with_cases(600))]

    /// Raw never changes: the frame handed in is as it was, the samples outside the window
    /// come back untouched, and the lineage gives the raw samples back from the repaired frame.
    #[test]
    fn raw_never_changes(raw in any_frame(), op in any_op(), start in -5..400i64, length in 1..3000i64) {
        let window = w(start, start + length);
        let kept = raw.clone();
        let out = repair(&raw, window, &op).unwrap();
        prop_assert_eq!(canonical(&raw), canonical(&kept));
        prop_assert_eq!(&raw.ts, &kept.ts);

        prop_assert!(out.frame.is_sorted());
        prop_assert_eq!(canonical(&out.lineage.revert(&out.frame).unwrap()), canonical(&raw));
        prop_assert_eq!(&Lineage::diff(&raw, &out.frame), &out.lineage);
        prop_assert!(out.lineage.ts.iter().all(|t| (window.start..window.end).contains(t)));

        let outside = |f: &SeriesFrame| -> Vec<(i64, u64, u8)> {
            canonical(f).into_iter().filter(|r| !(window.start..window.end).contains(&r.0)).collect()
        };
        prop_assert_eq!(outside(&out.frame), outside(&raw));
        if out.lineage.is_empty() {
            prop_assert_eq!(canonical(&out.frame), canonical(&raw));
        }
    }

    /// Skipping ahead to what can be estimated misses nothing: like-day adds exactly the
    /// missing timestamps for which a plain search over all usable samples finds a reference.
    #[test]
    fn like_day_adds_every_timestamp_that_has_a_reference(raw in any_frame(), days in 1..4usize) {
        let all = Window::new(-MIN, i64::MAX);
        let out = repair(&raw, all, &Op::ImputeLikeDay { days, same_weekday: false }).unwrap();
        let known: Vec<i64> = (0..raw.len()).filter(|&i| usable(raw.values[i], raw.quality[i])).map(|i| raw.ts[i]).collect();
        let has_reference = |t: i64| {
            (1..=days as i64).any(|k| known.iter().any(|u| (u - (t - k * NS_PER_DAY)).abs() <= MIN / 2 || (u - (t + k * NS_PER_DAY)).abs() <= MIN / 2))
        };
        let mut expected = Vec::new();
        let mut missing = 0usize;
        for pair in raw.ts.windows(2) {
            let mut t = pair[0] + MIN;
            while pair[1] - pair[0] > MIN + MIN / 2 && pair[1] - t > MIN / 2 {
                missing += 1;
                if has_reference(t) {
                    expected.push(t);
                }
                t += MIN;
            }
        }
        let added: Vec<i64> = (0..out.lineage.len()).filter(|&i| out.lineage.action[i] == Action::Added).map(|i| out.lineage.ts[i]).collect();
        prop_assert_eq!(&added, &expected);
        let holes = (0..raw.len()).filter(|&i| !usable(raw.values[i], raw.quality[i])).count();
        prop_assert_eq!(out.unrepaired, missing - expected.len() + holes - out.lineage.count(Action::Changed));
    }

    /// Skipping ahead across a leap day misses nothing: previous-year adds exactly the
    /// missing timestamps for which a plain search over all usable samples finds a reference
    /// within half an interval of the same date a year or two earlier.
    #[test]
    fn previous_year_adds_every_timestamp_that_has_a_reference(raw in leap_frame(), years in 1..=2usize) {
        let half = NS_PER_HOUR / 2;
        let window = Window::new(raw.ts[0], *raw.ts.last().unwrap() + NS_PER_HOUR);
        let out = repair(&raw, window, &Op::ImputePreviousYear { years }).unwrap();
        let has_reference = |t: i64| {
            (1..=years as u32)
                .filter_map(|k| crate::time::years_before(t, k))
                .any(|at| raw.ts.iter().any(|&u| u.abs_diff(at) <= half as u64))
        };
        let mut expected = Vec::new();
        let mut missing = 0usize;
        for pair in raw.ts.windows(2) {
            let mut t = pair[0] + NS_PER_HOUR;
            while pair[1] - pair[0] > NS_PER_HOUR + half && pair[1] - t > half {
                missing += 1;
                if has_reference(t) {
                    expected.push(t);
                }
                t += NS_PER_HOUR;
            }
        }
        let added: Vec<i64> = (0..out.lineage.len())
            .filter(|&i| out.lineage.action[i] == Action::Added)
            .map(|i| out.lineage.ts[i])
            .collect();
        prop_assert_eq!(&added, &expected);
        prop_assert_eq!(out.unrepaired, missing - expected.len());
    }

    /// What an imputer writes is finite and estimated, and it never removes a sample.
    #[test]
    fn imputers_only_estimate(raw in any_frame(), kind in 0..7u8, start in -5..400i64, length in 1..3000i64) {
        let op = match kind {
            0 => Op::ImputeLinear { max_gap_ns: None },
            1 => Op::ImputeLikeDay { days: 2, same_weekday: false },
            2 => Op::ImputeZero {},
            3 => Op::ImputePreviousYear { years: 2 },
            4 => Op::ImputeSeasonal { period_ns: NS_PER_DAY, cycles: 2, max_gap_ns: None },
            5 => Op::ImputeKalman { period_ns: NS_PER_DAY, cycles: 2 },
            _ => Op::ImputePrecedence {
                steps: vec![
                    Op::ImputePreviousYear { years: 1 },
                    Op::ImputeLikeDay { days: 1, same_weekday: false },
                    Op::ImputeZero {},
                ],
            },
        };
        let out = repair(&raw, w(start, start + length), &op).unwrap();
        prop_assert_eq!(out.lineage.count(Action::Removed), 0);
        for i in 0..out.lineage.len() {
            prop_assert!(out.lineage.after[i].is_finite());
            prop_assert_eq!(out.lineage.quality_after[i], Some(E));
            prop_assert!(out.lineage.quality_before[i].is_none_or(|q| !usable(out.lineage.before[i], q)));
        }
    }
}

#[test]
fn the_unrepaired_count_stops_at_the_largest_number() {
    // Three holes around a gap of nearly every timestamp there is, on a rhythm of one
    // nanosecond: nothing can be estimated, and the count is held, it does not wrap.
    let ts = vec![i64::MIN, i64::MAX - 1, i64::MAX - 1];
    let mut raw = SeriesFrame::with_default_quality(SeriesMeta::new("s"), ts, vec![f64::NAN; 3]).unwrap();
    raw.meta.expected_interval_ns = Some(1);
    let out = repair(&raw, Window::new(i64::MIN, i64::MAX), &Op::ImputeLinear { max_gap_ns: None }).unwrap();
    assert_eq!((out.unrepaired, out.lineage.ts.len()), (usize::MAX, 0));
}

#[test]
fn ranges_split_at_untouched_samples() {
    // Minutes 0..10, holes at 2, 3 and 7; minute 5 is clamped. Three runs: the gap 2..3, the
    // sample at 5 and the gap at 7, each separated from the next by samples left alone.
    let mut raw = at(&[0, 1, 4, 5, 6, 8, 9], &[1.0, 1.0, 1.0, 9.0, 1.0, 1.0, 1.0]);
    raw.meta.expected_interval_ns = Some(MIN);
    let filled = repair(&raw, w(0, 10), &Op::ImputeLinear { max_gap_ns: None }).unwrap();
    let clamped = repair(&filled.frame, w(0, 10), &Op::Clamp { min: None, max: Some(2.0) }).unwrap();
    let lineage = Lineage::diff(&raw, &clamped.frame);
    let range = |start: i64, end: i64, changed, added| LineageRange {
        start_ns: start * MIN,
        end_ns: end * MIN + 1,
        changed,
        added,
        removed: 0,
    };
    assert_eq!(
        lineage.ranges(&clamped.frame.ts, 1000),
        vec![range(2, 3, 0, 2), range(5, 5, 1, 0), range(7, 7, 0, 1)]
    );
    // Removed samples are not in the repaired frame; they still count and still join.
    let doubled = at(&[0, 1, 1, 2, 5, 5], &[1.0, 2.0, 3.0, 4.0, 5.0, 6.0]);
    let deduped = repair(&doubled, w(0, 10), &Op::Dedupe { keep: Keep::First }).unwrap();
    let ranges = deduped.lineage.ranges(&deduped.frame.ts, 1000);
    assert_eq!(
        ranges.iter().map(|r| (r.start_ns / MIN, r.removed)).collect::<Vec<_>>(),
        vec![(1, 1), (5, 1)]
    );
    assert!(Lineage::diff(&raw, &raw).ranges(&raw.ts, 1000).is_empty());
}

#[test]
fn ranges_join_down_to_the_limit() {
    // Every second sample is clamped: 50 ranges of one sample each.
    let ts: Vec<i64> = (0..100).collect();
    let values: Vec<f64> = (0..100).map(|i| if i % 2 == 0 { 9.0 } else { 1.0 }).collect();
    let out = repair(&at(&ts, &values), w(0, 100), &Op::Clamp { min: None, max: Some(2.0) }).unwrap();
    assert_eq!(out.lineage.ranges(&out.frame.ts, 1000).len(), 50);
    for max in [1, 7, 49, 50] {
        let joined = out.lineage.ranges(&out.frame.ts, max);
        assert!(joined.len() <= max, "{max}");
        assert_eq!(joined.iter().map(|r| r.changed).sum::<usize>(), 50);
        assert_eq!((joined[0].start_ns, joined[joined.len() - 1].end_ns), (0, 98 * MIN + 1));
        assert!(joined.windows(2).all(|p| p[0].end_ns <= p[1].start_ns));
    }
    assert_eq!(out.lineage.ranges(&out.frame.ts, 0).len(), 1);
}
