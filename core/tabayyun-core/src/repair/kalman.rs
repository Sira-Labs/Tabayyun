//! `impute.kalman`: the seasonal index plus a local linear trend of the seasonally adjusted
//! series, smoothed by a Kalman filter and a Rauch–Tung–Striebel smoother.

use super::fill::{fill, Usable};
use super::seasonal;
use super::{invalid, Patch};
use crate::error::Result;
use crate::finding::Window;
use crate::frame::SeriesFrame;

/// Most grid steps the smoother runs over (a quarter-hourly year is 35 040).
pub(super) const MAX_STEPS: usize = 500_000;

/// The level and the slope of the trend and the covariance of the estimate; `p` is
/// `[p00, p01, p11]` of the symmetric 2 × 2 matrix.
#[derive(Clone, Copy, Default)]
struct State {
    x: [f64; 2],
    p: [f64; 3],
}

impl State {
    /// One step ahead: `level' = level + slope`, `slope' = slope`, plus the process noise of
    /// the level and of the slope (both per step).
    fn predict(self, level_var: f64, slope_var: f64) -> Self {
        let (p00, p01, p11) = (self.p[0], self.p[1], self.p[2]);
        Self {
            x: [self.x[0] + self.x[1], self.x[1]],
            p: [
                p00 + 2.0 * p01 + p11 + level_var + slope_var / 3.0,
                p01 + p11 + slope_var / 2.0,
                p11 + slope_var,
            ],
        }
    }

    /// The update with an observation `y` of the level that has the variance `noise`.
    fn update(self, y: f64, noise: f64) -> Self {
        let (p00, p01, p11) = (self.p[0], self.p[1], self.p[2]);
        let s = p00 + noise;
        if !s.is_finite() || s <= 0.0 {
            return self;
        }
        let (k0, k1) = (p00 / s, p01 / s);
        let e = y - self.x[0];
        Self {
            x: [self.x[0] + k0 * e, self.x[1] + k1 * e],
            p: [p00 - k0 * p00, p01 - k0 * p01, p11 - k1 * p01],
        }
    }
}

/// The observation variance of the trend model, from the data: the spread (median absolute
/// deviation) of the differences of successive observations, halved, since each of the two
/// carries one noise. With fewer than four differences, a twentieth of the largest adjusted
/// value, squared. Never zero, so the covariance stays positive definite.
fn noise_variance(residuals: &[f64]) -> f64 {
    let scale = residuals.iter().copied().fold(0.0f64, |m, v| m.max(v.abs())).max(1.0);
    let diffs: Vec<f64> = residuals.windows(2).map(|w| w[1] - w[0]).collect();
    let spread = if diffs.len() >= 4 {
        let mut sorted = diffs.clone();
        sorted.sort_by(f64::total_cmp);
        let mid = sorted[sorted.len() / 2];
        let mut away: Vec<f64> = sorted.iter().map(|v| (v - mid).abs()).collect();
        away.sort_by(f64::total_cmp);
        let mad = away[away.len() / 2];
        (1.4826 * mad).powi(2) / 2.0
    } else {
        0.0
    };
    spread.max((0.05 * scale).powi(2)).max((1e-6 * scale).powi(2))
}

pub(super) fn kalman(
    raw: &SeriesFrame,
    lo: usize,
    hi: usize,
    window: Window,
    period_ns: i64,
    cycles: usize,
    known: &Usable,
) -> Result<Patch> {
    let grid = seasonal::check("impute.kalman", raw, period_ns, cycles)?;
    let nothing = |_t: i64| None::<f64>;
    let nowhere = |_t: i64| None::<i64>;
    // Grid steps are counted from the frame's first timestamp (from the window's start when
    // the frame is empty), to the nearest one.
    let g = i128::from(grid);
    let anchor = if raw.is_empty() { i128::from(window.start) } else { i128::from(raw.ts[0]) };
    let step_of = |t: i64| -> i128 { (i128::from(t) - anchor + g / 2).div_euclid(g) };
    let (first, last) = (step_of(window.start), step_of(window.end - 1));
    let window_steps = last - first + 1;
    // The grid positions the half-open window itself holds; the rounded end may touch one
    // step more.
    let positions = (i128::from(window.end) - i128::from(window.start) + g - 1) / g;
    if positions > MAX_STEPS as i128 {
        return Err(invalid(format!("impute.kalman: the window spans more than {MAX_STEPS} grid steps")));
    }
    if raw.is_empty() {
        return fill(raw, lo, hi, window, Some(grid), nothing, nowhere, None);
    }
    // The span the smoother runs over: the window and `cycles` periods on each side, shortened
    // so that the span stays within the limit.
    let margin = i128::from(cycles as i64) * i128::from(period_ns) / g;
    let span = margin.min((MAX_STEPS as i128 - window_steps) / 2).max(0);
    let (k_first, k_last) = (first - span, last + span);
    let n = (k_last - k_first + 1) as usize;
    // The observations: the usable samples seasonally adjusted, averaged per grid step.
    let mut obs = vec![0.0f64; n];
    let mut count = vec![0u32; n];
    for i in 0..known.ts.len() {
        let t = known.ts[i];
        let k = step_of(t);
        if k < k_first || k > k_last {
            continue;
        }
        let Some(s) = seasonal::index(known, t, period_ns, cycles, grid) else { continue };
        let d = known.values[i] - s;
        if !d.is_finite() {
            continue;
        }
        let at = (k - k_first) as usize;
        let c = count[at];
        let next = if c == 0 { d } else { obs[at] + (d - obs[at]) / (c as f64 + 1.0) };
        if next.is_finite() {
            obs[at] = next;
            count[at] = c + 1;
        }
    }
    let raw_residuals: Vec<f64> = (0..n).filter(|&i| count[i] > 0).map(|i| obs[i]).collect();
    if raw_residuals.is_empty() {
        return fill(raw, lo, hi, window, Some(grid), nothing, nowhere, None);
    }
    // The model works on the residuals divided by their largest magnitude: squares and
    // products of huge values would leave the numbers. The smoothed level comes back in the
    // series' units by the same factor.
    let biggest = raw_residuals.iter().fold(0.0f64, |m, v| m.max(v.abs()));
    let scale = if biggest > 0.0 { biggest } else { 1.0 };
    for i in 0..n {
        if count[i] > 0 {
            obs[i] /= scale;
        }
    }
    let residuals: Vec<f64> = raw_residuals.iter().map(|v| v / scale).collect();
    // The filter, then the smoother of Rauch, Tung and Striebel.
    let noise = noise_variance(&residuals);
    let (level_var, slope_var) = (noise / 100.0, noise / 1_000_000.0);
    let mut filt = vec![State::default(); n];
    let mut pred = vec![State::default(); n];
    let mut state = State { x: [residuals[0], 0.0], p: [100.0 * noise, 0.0, 0.01 * noise] };
    for i in 0..n {
        if i > 0 {
            state = state.predict(level_var, slope_var);
        }
        pred[i] = state;
        if count[i] > 0 {
            state = state.update(obs[i], noise);
        }
        filt[i] = state;
    }
    let mut smooth = vec![0.0f64; n];
    let mut xs = filt[n - 1].x;
    smooth[n - 1] = xs[0];
    for k in (0..n - 1).rev() {
        let f = filt[k];
        let next = pred[k + 1];
        let det = next.p[0] * next.p[2] - next.p[1] * next.p[1];
        if det > 0.0 {
            // P_f F' with F = [[1, 1], [0, 1]], times the inverse of P_p[k + 1].
            let (a00, a01) = (f.p[0] + f.p[1], f.p[1]);
            let (a10, a11) = (f.p[1] + f.p[2], f.p[2]);
            let (b00, b01, b11) = (next.p[2] / det, -next.p[1] / det, next.p[0] / det);
            let (d0, d1) = (xs[0] - next.x[0], xs[1] - next.x[1]);
            let x0 = f.x[0] + (a00 * b00 + a01 * b01) * d0 + (a00 * b01 + a01 * b11) * d1;
            let x1 = f.x[1] + (a10 * b00 + a11 * b01) * d0 + (a10 * b01 + a11 * b11) * d1;
            xs = if x0.is_finite() && x1.is_finite() { [x0, x1] } else { f.x };
        } else {
            xs = f.x;
        }
        smooth[k] = xs[0];
    }
    let estimate = |t: i64| -> Option<f64> {
        let k = step_of(t);
        if k < k_first || k > k_last {
            return None;
        }
        let level = smooth[(k - k_first) as usize];
        if !level.is_finite() {
            return None;
        }
        let s = seasonal::index(known, t, period_ns, cycles, grid)?;
        let out = s + level * scale;
        out.is_finite().then_some(out)
    };
    // There is an observation, so every timestamp of the window has a smoothed level.
    fill(raw, lo, hi, window, Some(grid), estimate, Some, None)
}
