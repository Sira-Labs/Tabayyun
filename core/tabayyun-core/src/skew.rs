//! Clock (timestamp) skew between two series (spec 083, story S17-5).
//!
//! A clock that runs ahead by δ stamps every sample of a series δ late: the value read at
//! 10:00:00 is stored under 10:00:30. Shifting the member by `s` in time and correlating it
//! with the reference finds the offset that lines the two up: the strongest correlation of
//! `reference(t)` with `member(t + s)` is reached at the member's skew `s = δ`.
//!
//! Both series are aligned on the group grid first and compared bin by bin. For a candidate
//! offset of `δ` bins with fraction `f`, the reference is read at bin `i + (1 − f)/2` and the
//! member at bin `i + (1 − f)/2 + δ`, linearly interpolated: the two interpolation fractions
//! are complementary (`(1 − f)/2` and `(1 + f)/2`), so both sides are smoothed by the same
//! amount and the correlation does not prefer a fractional offset just because interpolating
//! lowers the member's noise. The offset is searched coarsely over whole steps of the grid
//! and then finely by a ternary search inside the winning step, always within `±max_skew`.
//!
//! An RTU that stamps on its own schedule without moving the timestamps would hide the skew
//! from a timestamp check; estimating it from the values finds it anyway.

use crate::align::align;
use crate::cross::{MemberRole, SeriesGroup};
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
    /// Bin pairs the correlation rested on.
    pub points: usize,
}

/// Most coarse lags scored: a range wider than that many grid steps is searched in wider
/// steps, so a large `max_skew` on a fine grid stays bounded.
const MAX_COARSE_LAGS: i64 = 200;
/// Ternary search steps inside the winning step.
const SEARCH_STEPS: usize = 40;

/// Linear interpolation of `col` at fractional index `x`; NaN outside the column or next to
/// a missing bin.
fn lerp(col: &[f64], x: f64) -> f64 {
    let Some(last) = col.len().checked_sub(1) else { return f64::NAN };
    if !(0.0..=last as f64).contains(&x) {
        return f64::NAN;
    }
    let k = x.floor() as usize;
    let f = x - k as f64;
    let (a, b) = if k + 1 < col.len() { (col[k], col[k + 1]) } else { (col[k], col[k]) };
    if a.is_finite() && b.is_finite() {
        a + f * (b - a)
    } else {
        f64::NAN
    }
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
/// the two do not overlap on at least `min_points` bins, or either series is constant over
/// them (no correlation exists). The result is never outside `±max_skew_ns`.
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
    let aligned = align(&[reference, member], Some(grid_ns));
    if aligned.columns.len() < 2 || aligned.is_empty() {
        return None;
    }
    let (rc, mc) = (&aligned.columns[0], &aligned.columns[1]);
    let limit = max_skew_ns as f64 / grid_ns as f64;
    // Correlation at an offset of `delta` bins with complementary interpolation fractions.
    let at = |delta: f64| -> Option<(f64, usize)> {
        if !delta.is_finite() || delta.abs() > limit + 1e-9 {
            return None;
        }
        let frac = delta - delta.floor();
        let a = (1.0 - frac) / 2.0;
        let mut xs = Vec::with_capacity(rc.len());
        let mut ys = Vec::with_capacity(mc.len());
        for i in 0..rc.len() {
            let x = lerp(rc, i as f64 + a);
            let y = lerp(mc, i as f64 + a + delta);
            if x.is_finite() && y.is_finite() {
                xs.push(x);
                ys.push(y);
            }
        }
        pearson(&xs, &ys).filter(|&(_, n)| n >= min_points)
    };
    // Coarse: whole steps inside the range, widened so at most MAX_COARSE_LAGS lags run.
    let whole = (limit.floor().max(0.0)).min(i64::MAX as f64) as i64;
    let step = (whole / MAX_COARSE_LAGS).max(1);
    let mut best_lag = 0i64;
    let mut best: Option<(f64, usize)> = None;
    let mut lag = -whole;
    loop {
        if let Some(c) = at(lag as f64).filter(|c| best.is_none_or(|b| c.0 > b.0)) {
            best = Some(c);
            best_lag = lag;
        }
        if lag > whole - step {
            break;
        }
        lag += step;
    }
    let (_, best_points) = best?;
    // Fine: the winning step and its neighbours, clipped to ±max_skew.
    let mut a = ((best_lag - step) as f64).max(-limit);
    let mut b = ((best_lag + step) as f64).min(limit);
    for _ in 0..SEARCH_STEPS {
        let m1 = a + (b - a) / 3.0;
        let m2 = b - (b - a) / 3.0;
        let c1 = at(m1).map(|c| c.0).unwrap_or(f64::NEG_INFINITY);
        let c2 = at(m2).map(|c| c.0).unwrap_or(f64::NEG_INFINITY);
        if c1 < c2 {
            a = m1;
        } else {
            b = m2;
        }
    }
    let s = (a + b) / 2.0;
    let (offset_ns, correlation, points) = match (at(s), best) {
        (Some((c, n)), Some((bc, _))) if c >= bc => {
            let off = (s * grid_ns as f64).clamp(-(max_skew_ns as f64), max_skew_ns as f64);
            (off.round() as i64, c, n)
        }
        (_, Some((bc, _))) => (best_lag * grid_ns, bc, best_points),
        _ => return None,
    };
    let zero = at(0.0).map(|c| c.0).unwrap_or(f64::NAN);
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

/// The index of the group's reference member: the first `input`, else the first member.
pub fn reference_index(group: &SeriesGroup) -> usize {
    group.members.iter().position(|m| m.role == MemberRole::Input).unwrap_or(0)
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::frame::SeriesMeta;
    use crate::synth::Rng;
    use crate::time::NS_PER_MIN;

    const T0: i64 = 1_704_067_200 * 1_000_000_000;
    const STEP: i64 = NS_PER_MIN;

    /// A one-minute series with a 15-minute load swing and `noise` relative noise, whose
    /// readings belong `skew_s` seconds earlier (a clock running `skew_s` ahead: its samples
    /// are stamped on the schedule but carry the values of `skew_s` before).
    fn sine(id: &str, seed: u64, skew_s: i64, noise: f64, n: usize) -> SeriesFrame {
        let mut rng = Rng::new(seed);
        let ts: Vec<i64> = (0..n as i64).map(|i| T0 + i * STEP).collect();
        let values: Vec<f64> = (0..n)
            .map(|i| {
                let t = (T0 + i as i64 * STEP - skew_s * NS_PER_SEC) as f64 / 1e9;
                let v = 100.0 + 30.0 * (t * std::f64::consts::TAU / 900.0).sin();
                v * (1.0 + noise * rng.normal())
            })
            .collect();
        SeriesFrame::with_default_quality(SeriesMeta::new(id), ts, values).unwrap()
    }

    #[test]
    fn aligned_series_have_no_skew() {
        let a = sine("in", 1, 0, 0.002, 3 * 1440);
        let b = sine("out", 2, 0, 0.002, 3 * 1440);
        let e = estimate(&a, &b, STEP, 5 * NS_PER_MIN, 24).unwrap();
        assert!(e.offset_ns.abs() <= NS_PER_SEC, "{e:?}");
        assert!(e.correlation > 0.99);
    }

    #[test]
    fn aligned_series_with_heavy_noise_are_not_pushed_to_an_offset() {
        // Interpolation must not favour fractional offsets through noise smoothing.
        let a = sine("in", 1, 0, 0.02, 3 * 1440);
        let b = sine("out", 2, 0, 0.02, 3 * 1440);
        for grid in [STEP, 10 * NS_PER_MIN] {
            let e = estimate(&a, &b, grid, 5 * NS_PER_MIN, 24).unwrap();
            assert!(e.offset_ns.abs() <= 2 * NS_PER_SEC, "grid {grid}: {e:?}");
        }
    }

    #[test]
    fn a_member_stamped_thirty_seconds_late_is_estimated_ahead() {
        let a = sine("in", 1, 0, 0.002, 3 * 1440);
        let b = sine("out", 2, 30, 0.002, 3 * 1440);
        let e = estimate(&a, &b, STEP, 5 * NS_PER_MIN, 24).unwrap();
        assert!((e.offset_ns - 30 * NS_PER_SEC).abs() <= 2 * NS_PER_SEC, "{e:?}");
        assert!(e.correlation > e.correlation_at_zero);
    }

    #[test]
    fn a_member_stamped_behind_is_negative() {
        let a = sine("in", 1, 0, 0.002, 3 * 1440);
        let b = sine("out", 2, -20, 0.002, 3 * 1440);
        let e = estimate(&a, &b, STEP, 5 * NS_PER_MIN, 24).unwrap();
        assert!((e.offset_ns + 20 * NS_PER_SEC).abs() <= 2 * NS_PER_SEC, "{e:?}");
    }

    #[test]
    fn a_skew_beyond_the_search_range_is_capped_at_the_range() {
        let a = sine("in", 1, 0, 0.0, 3 * 1440);
        let b = sine("out", 2, 600, 0.0, 3 * 1440);
        let e = estimate(&a, &b, STEP, 5 * NS_PER_MIN, 24).unwrap();
        assert!(e.offset_ns.abs() <= 5 * NS_PER_MIN, "{e:?}");
        // The range is not a multiple of the grid: the answer still stays inside ±max_skew.
        let e = estimate(&a, &b, 10 * NS_PER_MIN, 5 * NS_PER_MIN, 24).unwrap();
        assert!(e.offset_ns.abs() <= 5 * NS_PER_MIN, "{e:?}");
    }

    #[test]
    fn a_grid_step_need_not_divide_the_range() {
        // Grid 10 min, max_skew 5 min: only lag 0 is a whole step inside the range; a 3 min
        // skew of a slow (6 h) curve is still found by the fine search.
        let slow = |id: &str, skew_s: i64| {
            let ts: Vec<i64> = (0..3 * 1440).map(|i| T0 + i as i64 * STEP).collect();
            let values: Vec<f64> = (0..3 * 1440)
                .map(|i| {
                    let t = (T0 + i as i64 * STEP - skew_s * NS_PER_SEC) as f64 / 1e9;
                    100.0 + 30.0 * (t * std::f64::consts::TAU / 21600.0).sin()
                })
                .collect();
            SeriesFrame::with_default_quality(SeriesMeta::new(id), ts, values).unwrap()
        };
        let (a, b) = (slow("in", 0), slow("out", 180));
        let e = estimate(&a, &b, 10 * NS_PER_MIN, 5 * NS_PER_MIN, 24).unwrap();
        assert!(e.offset_ns.abs() <= 5 * NS_PER_MIN, "{e:?}");
        assert!((e.offset_ns - 180 * NS_PER_SEC).abs() <= 15 * NS_PER_SEC, "{e:?}");
    }

    #[test]
    fn constant_or_short_series_have_no_estimate() {
        let flat = SeriesFrame::with_default_quality(
            SeriesMeta::new("flat"),
            (0..144).map(|i| T0 + i * STEP).collect(),
            vec![1.0; 144],
        )
        .unwrap();
        let a = sine("in", 1, 0, 0.0, 3 * 1440);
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
