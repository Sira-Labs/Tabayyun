//! Clock (timestamp) skew between two series (spec 083, story S17-5).
//!
//! A clock that runs ahead by δ stamps every sample of a series δ late: the value read at
//! 10:00:00 is stored under 10:00:30. Shifting the member by `s` in time and correlating it
//! with the reference finds the offset that lines the two up: the strongest correlation of
//! `reference(t)` with `member(t + s)` is reached at the member's skew `s = δ`.
//!
//! The search is coarse on the grid (integer bins) and fine inside the winning bin by a
//! ternary search, with the member linearly interpolated between its own samples. It only
//! speaks when both series vary, overlap enough and correlate; a clock offset is estimated
//! from the values, not from the timestamps (which an RTU that stamps on its own schedule
//! without moving them would hide).

use crate::frame::SeriesFrame;
use crate::time::NS_PER_SEC;

/// One member's clock offset against the reference.
#[derive(Debug, Clone, Copy, PartialEq)]
pub struct Estimate {
    /// Member's clock ahead of the reference by this many ns (positive: stamped later).
    pub offset_ns: i64,
    /// Pearson correlation at the best offset.
    pub correlation: f64,
    /// Pearson correlation at zero offset.
    pub correlation_at_zero: f64,
    /// Reference samples the correlation rested on.
    pub points: usize,
}

/// Most reference samples the estimate uses; a longer series is taken at an even stride so
/// a year of seconds stays fast.
const MAX_POINTS: usize = 20_000;
/// Ternary search steps: from a full grid width this resolves a nanosecond-scale fraction
/// of a second for any grid up to a minute.
const SEARCH_STEPS: usize = 40;

/// A member's usable samples as strictly increasing (time, value) pairs.
fn usable(frame: &SeriesFrame) -> (Vec<i64>, Vec<f64>) {
    let frame = frame.normalized().0;
    let mut ts = Vec::with_capacity(frame.len());
    let mut values = Vec::with_capacity(frame.len());
    for i in 0..frame.len() {
        if frame.values[i].is_finite() && frame.quality[i].is_usable() {
            ts.push(frame.ts[i]);
            values.push(frame.values[i]);
        }
    }
    (ts, values)
}

/// The member's value at `t`, linearly interpolated between its neighbouring samples; NaN
/// outside the member's extent or between samples further apart than `max_gap`.
fn at(ts: &[i64], values: &[f64], t: i64, max_gap: i64) -> f64 {
    let k = ts.partition_point(|&x| x < t);
    if k == 0 || k >= ts.len() {
        return if k == 0 && ts.first() == Some(&t) { values[0] } else { f64::NAN };
    }
    if ts[k] == t {
        return values[k];
    }
    let (t0, t1) = (ts[k - 1], ts[k]);
    if t1.saturating_sub(t0) > max_gap || t1 <= t0 {
        return f64::NAN;
    }
    let f = (t - t0) as f64 / (t1 - t0) as f64;
    values[k - 1] + f * (values[k] - values[k - 1])
}

/// Pearson correlation of the finite pairs.
fn pearson(xs: &[f64], ys: &[f64]) -> Option<(f64, usize)> {
    let (mut n, mut sx, mut sy, mut sxx, mut syy, mut sxy) = (0usize, 0.0, 0.0, 0.0, 0.0, 0.0);
    for (&x, &y) in xs.iter().zip(ys) {
        if x.is_finite() && y.is_finite() {
            n += 1;
            sx += x;
            sy += y;
            sxx += x * x;
            syy += y * y;
            sxy += x * y;
        }
    }
    if n < 3 {
        return None;
    }
    let nf = n as f64;
    let vx = sxx - sx * sx / nf;
    let vy = syy - sy * sy / nf;
    if vx <= 0.0 || vy <= 0.0 {
        return None;
    }
    Some(((sxy - sx * sy / nf) / (vx * vy).sqrt(), n))
}

/// Estimate the member's clock offset against the reference on the `grid_ns` grid, searching
/// offsets in `[-max_skew_ns, +max_skew_ns]`. `None` when the grid or range is not positive,
/// the two do not overlap on at least `min_points` reference samples, or either series is
/// constant over them (no correlation exists).
pub fn estimate(
    reference: &SeriesFrame,
    member: &SeriesFrame,
    grid_ns: i64,
    max_skew_ns: i64,
    min_points: usize,
) -> Option<Estimate> {
    if grid_ns <= 0 || max_skew_ns <= 0 || min_points < 3 {
        return None;
    }
    // The reference's own samples (a bin mean's representative instant is its samples' mean
    // time, not the bin centre, so the raw samples are used as they are).
    let (rt, rv) = usable(reference);
    let (mts, mval) = usable(member);
    if rt.len() < min_points || mts.len() < 2 {
        return None;
    }
    // An even stride keeps every correlation under MAX_POINTS samples.
    let stride = rt.len().div_ceil(MAX_POINTS).max(1);
    let rt: Vec<i64> = rt.iter().step_by(stride).copied().collect();
    let rv: Vec<f64> = rv.iter().step_by(stride).copied().collect();
    let max_gap = grid_ns.saturating_mul(3).max(1);
    let at_offset = |s: f64| -> Option<(f64, usize)> {
        let ys: Vec<f64> =
            rt.iter().map(|&t| at(&mts, &mval, t.saturating_add(s.round() as i64), max_gap)).collect();
        pearson(&rv, &ys)
    };
    let score = |s: f64| -> Option<(f64, usize)> { at_offset(s).filter(|&(_, n)| n >= min_points) };
    // Coarse: integer grid lags, then fine inside the winning lag's bin.
    let k = (max_skew_ns + grid_ns - 1) / grid_ns;
    let mut best_lag = 0i64;
    let mut best: Option<(f64, usize)> = None;
    for lag in -k..=k {
        let s = (lag * grid_ns) as f64;
        if let Some(c) = score(s).filter(|c| best.is_none_or(|b| c.0 > b.0)) {
            best = Some(c);
            best_lag = lag;
        }
    }
    best?;
    let lo = ((best_lag - 1) * grid_ns).max(-max_skew_ns).max(i64::MIN / 2) as f64;
    let hi = ((best_lag + 1) * grid_ns).min(max_skew_ns).min(i64::MAX / 2) as f64;
    let (mut a, mut b) = (lo, hi);
    for _ in 0..SEARCH_STEPS {
        let m1 = a + (b - a) / 3.0;
        let m2 = b - (b - a) / 3.0;
        let c1 = score(m1).map(|c| c.0).unwrap_or(f64::NEG_INFINITY);
        let c2 = score(m2).map(|c| c.0).unwrap_or(f64::NEG_INFINITY);
        if c1 < c2 {
            a = m1;
        } else {
            b = m2;
        }
    }
    let s = (a + b) / 2.0;
    let (correlation, points) = score(s).or(best)?;
    let zero = at_offset(0.0).map(|c| c.0).unwrap_or(f64::NAN);
    // Refuse a fine result that lost to the coarse lag (a non-unimodal bin): keep the lag.
    let (offset_ns, correlation) = if correlation < best.map(|b| b.0).unwrap_or(f64::NEG_INFINITY) {
        let (c, _) = best?;
        (best_lag * grid_ns, c)
    } else {
        (s.round() as i64, correlation)
    };
    Some(Estimate { offset_ns, correlation, correlation_at_zero: zero, points })
}

/// One member's column of aligned bin values moved forward by `offset_ns` (the correction of a
/// clock ahead by that much: its values lag, so the value of bin `i` is read at `i + offset /
/// grid`, linearly interpolated between neighbouring bins; NaN where a neighbour is missing or
/// the result falls outside the column).
pub fn shift_column(column: &[f64], offset_ns: i64, grid_ns: i64) -> Vec<f64> {
    let mut out = vec![f64::NAN; column.len()];
    if grid_ns <= 0 || column.is_empty() {
        return out;
    }
    let d = offset_ns as f64 / grid_ns as f64;
    let last = (column.len() - 1) as f64;
    for (i, slot) in out.iter_mut().enumerate() {
        let x = i as f64 + d;
        if !(0.0..=last).contains(&x) {
            continue;
        }
        let k = x.floor() as usize;
        let f = x - k as f64;
        let (a, b) = if k + 1 < column.len() { (column[k], column[k + 1]) } else { (column[k], column[k]) };
        if a.is_finite() && b.is_finite() {
            *slot = a + f * (b - a);
        }
    }
    out
}

/// The offset as seconds, for summaries and evidence.
pub fn seconds(offset_ns: i64) -> f64 {
    (offset_ns as f64 / NS_PER_SEC as f64 * 1000.0).round() / 1000.0
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::frame::SeriesMeta;
    use crate::synth::Rng;
    use crate::time::NS_PER_MIN;

    const T0: i64 = 1_704_067_200 * 1_000_000_000;
    const STEP: i64 = NS_PER_MIN;

    /// A one-minute series with a 15-minute load swing and 0.2 % noise, stamped `skew_s`
    /// seconds late (its values belong to the unskewed schedule).
    fn sine(id: &str, seed: u64, skew_s: i64, n: usize) -> SeriesFrame {
        let mut rng = Rng::new(seed);
        let ts: Vec<i64> = (0..n as i64).map(|i| T0 + i * STEP + skew_s * NS_PER_SEC).collect();
        let values: Vec<f64> = (0..n)
            .map(|i| {
                let t = (T0 + i as i64 * STEP) as f64 / 1e9;
                let v = 100.0 + 30.0 * (t * std::f64::consts::TAU / 900.0).sin();
                v * (1.0 + 0.002 * rng.normal())
            })
            .collect();
        SeriesFrame::with_default_quality(SeriesMeta::new(id), ts, values).unwrap()
    }

    #[test]
    fn aligned_series_have_no_skew() {
        let a = sine("in", 1, 0, 3 * 1440);
        let b = sine("out", 2, 0, 3 * 1440);
        let e = estimate(&a, &b, STEP, 5 * NS_PER_MIN, 24).unwrap();
        assert!(e.offset_ns.abs() <= NS_PER_SEC, "{e:?}");
        assert!(e.correlation > 0.99);
    }

    #[test]
    fn a_member_stamped_thirty_seconds_late_is_estimated_ahead() {
        let a = sine("in", 1, 0, 3 * 1440);
        let b = sine("out", 2, 30, 3 * 1440);
        let e = estimate(&a, &b, STEP, 5 * NS_PER_MIN, 24).unwrap();
        assert!((e.offset_ns - 30 * NS_PER_SEC).abs() <= 2 * NS_PER_SEC, "{e:?}");
        assert!(e.correlation > e.correlation_at_zero);
    }

    #[test]
    fn a_member_stamped_behind_is_negative() {
        let a = sine("in", 1, 0, 3 * 1440);
        let b = sine("out", 2, -20, 3 * 1440);
        let e = estimate(&a, &b, STEP, 5 * NS_PER_MIN, 24).unwrap();
        assert!((e.offset_ns + 20 * NS_PER_SEC).abs() <= 2 * NS_PER_SEC, "{e:?}");
    }

    #[test]
    fn a_skew_beyond_the_search_range_is_not_found_at_its_value() {
        let a = sine("in", 1, 0, 3 * 1440);
        let b = sine("out", 2, 600, 3 * 1440);
        let e = estimate(&a, &b, STEP, 5 * NS_PER_MIN, 24).unwrap();
        assert!(e.offset_ns.abs() <= 5 * NS_PER_MIN, "{e:?}");
    }

    #[test]
    fn constant_or_short_series_have_no_estimate() {
        let flat = SeriesFrame::with_default_quality(
            SeriesMeta::new("flat"),
            (0..144).map(|i| T0 + i * STEP).collect(),
            vec![1.0; 144],
        )
        .unwrap();
        let a = sine("in", 1, 0, 3 * 144);
        assert!(estimate(&a, &flat, STEP, 5 * NS_PER_MIN, 24).is_none());
        assert!(estimate(&a, &a, STEP, 5 * NS_PER_MIN, 100_000).is_none());
        assert!(estimate(&a, &a, STEP, 0, 24).is_none());
        assert!(estimate(&a, &a, 0, 5 * NS_PER_MIN, 24).is_none());
    }

    #[test]
    fn shift_column_moves_values_forward_and_keeps_the_edges_nan() {
        let col = vec![0.0, 10.0, 20.0, 30.0];
        // A quarter bin forward: 2.5, 12.5, 22.5, and the last falls off the end.
        let out = shift_column(&col, 250, 1000);
        assert!((out[0] - 2.5).abs() < 1e-9 && (out[1] - 12.5).abs() < 1e-9 && (out[2] - 22.5).abs() < 1e-9);
        assert!(out[3].is_nan());
        // Backward: the first falls off the front.
        let out = shift_column(&col, -1000, 1000);
        assert!(out[0].is_nan() && out[1] == 0.0 && out[2] == 10.0 && out[3] == 20.0);
        assert!(shift_column(&[], 1, 1000).is_empty());
        assert!(shift_column(&col, 1, 0).iter().all(|v| v.is_nan()));
    }
}
