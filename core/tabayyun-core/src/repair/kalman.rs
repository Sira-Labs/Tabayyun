//! `impute.kalman` (spec 061): holes and missing timestamps get the level a Kalman smoother
//! estimates from the samples around the gap, plus the seasonal profile when a period is
//! given.

use super::fill::{fill, interval, Usable};
use super::reference::{between, first_estimable, share, Profile};
use super::{invalid, Patch};
use crate::error::Result;
use crate::finding::Window;
use crate::frame::SeriesFrame;

/// How many sampling intervals before the window's start and after its end the smoother
/// takes observations from.
pub const CONTEXT_STEPS: i64 = 288;

/// The ratios of the level's variance per sampling interval to the observation noise that
/// are tried, smallest first.
const RATIOS: [f64; 7] = [1e-4, 1e-3, 1e-2, 1e-1, 1.0, 1e1, 1e2];

/// One pass of the filter of a local level with the given variance ratio.
///
/// `steps[i]` is the time from observation `i - 1` to `i` in sampling intervals. The noise
/// variance is the unit, so every variance here is a ratio to it and the levels do not
/// depend on it. The first observation starts the level. Returns the filtered levels, their
/// variances and the likelihood of the observations with the noise variance at its best
/// value, up to a constant.
fn filter(steps: &[f64], y: &[f64], ratio: f64) -> (Vec<f64>, Vec<f64>, f64) {
    let n = y.len();
    let (mut level, mut variance) = (Vec::with_capacity(n), Vec::with_capacity(n));
    let (mut x, mut p) = (y[0], 1.0);
    level.push(x);
    variance.push(p);
    let (mut squares, mut logs) = (0.0, 0.0);
    for i in 1..n {
        // The variance before the observation is positive and the innovation's at least the
        // noise's 1, so nothing here divides by zero, whatever the observations are.
        let predicted = p + ratio * steps[i];
        let spread = predicted + 1.0;
        let innovation = y[i] - x;
        x += predicted / spread * innovation;
        p = predicted / spread;
        squares += innovation * innovation / spread;
        logs += spread.ln();
        level.push(x);
        variance.push(p);
    }
    // A series the model fits without error has a noise variance of zero and a likelihood
    // without bound, for every ratio alike.
    let likelihood = -0.5 * ((n - 1) as f64 * (squares / (n - 1) as f64).ln() + logs);
    (level, variance, likelihood)
}

/// The smoothed level at every observation, for the ratio of [`RATIOS`] with the highest
/// likelihood (the smaller one of equals). None for fewer than three observations and when
/// a level is not a number.
fn smooth(ts: &[i64], y: &[f64], grid: i64) -> Option<Vec<f64>> {
    let n = y.len();
    if n < 3 {
        return None;
    }
    let mut steps = vec![0.0; n];
    for i in 1..n {
        steps[i] = (i128::from(ts[i]) - i128::from(ts[i - 1])) as f64 / grid as f64;
    }
    // The filter runs on the observations as shares of the largest: the square of a huge
    // innovation would leave the numbers, every likelihood would be the same and the first
    // ratio would win. Neither the best ratio nor the levels depend on the unit.
    let unit = y.iter().fold(0.0f64, |most, v| most.max(v.abs()));
    let unit = if unit > 0.0 { unit } else { 1.0 };
    let scaled: Vec<f64> = y.iter().map(|v| v / unit).collect();
    let y = &scaled[..];
    let mut best = (RATIOS[0], filter(&steps, y, RATIOS[0]));
    for ratio in &RATIOS[1..] {
        let run = filter(&steps, y, *ratio);
        if run.2 > best.1 .2 {
            best = (*ratio, run);
        }
    }
    let (ratio, (mut level, variance, _)) = best;
    // Backwards: each level moves towards what the later observations say about it. The
    // filtered variance is positive, so the predicted one below it is too.
    for i in (0..n - 1).rev() {
        let predicted = variance[i] + ratio * steps[i + 1];
        level[i] += variance[i] / predicted * (level[i + 1] - level[i]);
    }
    // A level lies between the smallest and the largest observation, so it has a value in
    // their unit again.
    for v in &mut level {
        *v *= unit;
    }
    level.iter().all(|v| v.is_finite()).then_some(level)
}

/// The parameters of `impute.kalman`.
pub(super) struct Params {
    pub(super) period_ns: Option<i64>,
    pub(super) periods: usize,
    pub(super) max_gap_ns: Option<i64>,
}

pub(super) fn kalman(
    raw: &SeriesFrame,
    lo: usize,
    hi: usize,
    window: Window,
    params: Params,
    known: &Usable,
) -> Result<Patch> {
    const METHOD: &str = "impute.kalman";
    let Params { period_ns, periods, max_gap_ns } = params;
    if max_gap_ns.is_some_and(|g| g <= 0) {
        return Err(invalid(format!("{METHOD}: max_gap_ns must be positive")));
    }
    // Without a period `periods` is not used, and is not checked.
    let profile =
        period_ns.map(|period| Profile::new(known, METHOD, interval(raw), period, periods)).transpose()?;
    let Some(grid) = interval(raw) else {
        return Err(invalid(format!("{METHOD} needs the series' sampling interval")));
    };
    // The observations: the usable samples around and inside the window, less the profile at
    // their time when there is one to take out.
    let reach = i128::from(CONTEXT_STEPS) * i128::from(grid);
    let context = i128::from(window.start) - reach..=i128::from(window.end) + reach;
    let from = known.ts.partition_point(|&u| i128::from(u) < *context.start());
    let to = known.ts.partition_point(|&u| i128::from(u) <= *context.end());
    let (mut ts, mut y) = (Vec::with_capacity(to - from), Vec::with_capacity(to - from));
    for i in from..to {
        let seasonal = match &profile {
            Some(profile) => profile.at(known.ts[i]),
            None => Some(0.0),
        };
        if let Some(v) = seasonal.map(|s| known.values[i] - s).filter(|v| v.is_finite()) {
            ts.push(known.ts[i]);
            y.push(v);
        }
    }
    let level = smooth(&ts, &y, grid);
    // The observations before and after `t`, when the smoother ran, there is one on each
    // side and they are close enough. Every timestamp of one gap has the same two.
    let around = |t: i64| -> Option<(usize, usize)> {
        level.as_ref()?;
        let before = ts.partition_point(|&u| u < t).checked_sub(1)?;
        let after = Some(ts.partition_point(|&u| u <= t)).filter(|&i| i < ts.len())?;
        let apart = i128::from(ts[after]) - i128::from(ts[before]);
        max_gap_ns.is_none_or(|g| apart <= i128::from(g)).then_some((before, after))
    };
    let estimate = |t: i64| {
        let (before, after) = around(t)?;
        let level = level.as_ref()?;
        // Between two observations the smoothed level is the line between theirs.
        let at = between(level[before], level[after], share(ts[before], t, ts[after]));
        let seasonal = match &profile {
            Some(profile) => profile.at(t)?,
            None => 0.0,
        };
        Some(at + seasonal).filter(|v| v.is_finite())
    };
    // A gap can be estimated where it lies between two observations and, with a period, the
    // profile exists. Without a period the line between two levels is always a number, so
    // every timestamp of such a gap is filled.
    let hope = |t: i64| {
        let (_, after) = around(t)?;
        match &profile {
            Some(profile) => {
                let within = |u: i64| profile.hope(u).filter(|c| *c < ts[after]);
                first_estimable(t, grid, within, estimate)
            }
            None => Some(t),
        }
    };
    fill(raw, lo, hi, window, Some(grid), estimate, hope, None)
}
