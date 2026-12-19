//! The seasonal profile the seasonal and the Kalman imputer share (spec 061): what a series
//! does at the same phase of its rhythm in the periods before and after a time.
//!
//! `impute.like_day` has its own lookup in `fill.rs`; the two are to be folded together once
//! that function has settled.

use super::fill::Usable;
use super::invalid;
use crate::error::Result;

/// The reference periods of a series: its usable samples a whole number of periods away.
pub(super) struct Profile<'a> {
    known: &'a Usable,
    grid: i64,
    period: i128,
    periods: i128,
}

impl<'a> Profile<'a> {
    /// The profile over `periods` periods of `period_ns` before and after a time, for a series
    /// sampled every `grid`.
    ///
    /// Errors, each naming `method` and the parameter: `periods` outside 1 to 60, a period
    /// that is not positive, no sampling interval, a period below two sampling intervals.
    pub(super) fn new(
        known: &'a Usable,
        method: &str,
        grid: Option<i64>,
        period_ns: i64,
        periods: usize,
    ) -> Result<Self> {
        if !(1..=60).contains(&periods) {
            return Err(invalid(format!("{method}: periods must be 1 to 60")));
        }
        if period_ns <= 0 {
            return Err(invalid(format!("{method}: period_ns must be positive")));
        }
        let Some(grid) = grid else {
            return Err(invalid(format!("{method} needs the series' sampling interval")));
        };
        // Below two intervals a time's reference would be its own neighbour.
        if i128::from(period_ns) < 2 * i128::from(grid) {
            return Err(invalid(format!("{method}: period_ns must be at least two sampling intervals")));
        }
        Ok(Self { known, grid, period: i128::from(period_ns), periods: periods as i128 })
    }

    /// The series' sampling interval.
    pub(super) fn grid(&self) -> i64 {
        self.grid
    }

    /// How far away, in time, the references of a timestamp lie.
    fn shifts(&self) -> impl Iterator<Item = i128> + '_ {
        (1..=self.periods).flat_map(|k| [-k * self.period, k * self.period])
    }

    /// The profile at `t`: the mean of the usable samples within half an interval of `t` a
    /// whole number of periods away. None without any such sample.
    pub(super) fn at(&self, t: i64) -> Option<f64> {
        let (mut n, mut least, mut most) = (0usize, f64::INFINITY, f64::NEG_INFINITY);
        let found = || {
            self.shifts()
                .filter_map(|shift| i64::try_from(i128::from(t) + shift).ok())
                .filter_map(|at| self.known.near(at, self.grid / 2))
        };
        for v in found() {
            n += 1;
            least = least.min(v);
            most = most.max(v);
        }
        // Shares are summed so that no partial sum leaves the numbers, and the mean is held
        // between its smallest and largest reference, where rounding could carry it past.
        (n > 0).then(|| found().map(|v| v / n as f64).sum::<f64>().clamp(least, most))
    }

    /// The first time from `t` on at which the profile exists, or None when it does not
    /// anywhere later.
    ///
    /// For one reference period that is where the next usable sample at or after that
    /// period's time comes into reach; [`Profile::at`] gives a value at exactly those times.
    pub(super) fn hope(&self, t: i64) -> Option<i64> {
        let range = i128::from(i64::MIN)..=i128::from(i64::MAX);
        let tolerance = i128::from(self.grid / 2);
        let t = i128::from(t);
        self.shifts()
            .filter_map(|shift| {
                let from = i64::try_from((t + shift - tolerance).max(*range.start())).ok()?;
                let sample = i128::from(*self.known.ts.get(self.known.ts.partition_point(|&u| u < from))?);
                let at = t.max(sample - shift - tolerance).max(range.start() - shift);
                range.contains(&(at + shift)).then_some(at)
            })
            .min()
            .and_then(|at| i64::try_from(at).ok())
    }
}

/// The first time from `t` on at which `estimate` succeeds, for the `hope` of
/// [`fill`](super::fill::fill): `t` is a missing timestamp of a gap on the rhythm of `grid`.
///
/// `reach` says where the next estimate can be expected (the profile exists there). An
/// estimate that fails there all the same, because its sum is not a number, sends the search
/// on to the gap's next timestamp, so that what this returns can always be filled. That takes
/// one step per timestamp that has a profile, never one per timestamp of the gap.
pub(super) fn first_estimable(
    t: i64,
    grid: i64,
    reach: impl Fn(i64) -> Option<i64>,
    estimate: impl Fn(i64) -> Option<f64>,
) -> Option<i64> {
    let mut t = t;
    loop {
        let candidate = reach(t)?;
        if estimate(candidate).is_some() {
            return Some(candidate);
        }
        let (from, grid) = (i128::from(t), i128::from(grid));
        t = i64::try_from(from + ((i128::from(candidate) - from) / grid + 1) * grid).ok()?;
    }
}

/// The value at `share` of the way from `v0` to `v1`.
pub(super) fn between(v0: f64, v1: f64, share: f64) -> f64 {
    // The difference of two huge values of opposite sign is not a number any more; the
    // weighted form of the same line always is.
    let direct = v0 + (v1 - v0) * share;
    if direct.is_finite() {
        direct
    } else {
        v0 * (1.0 - share) + v1 * share
    }
}

/// How far `t` lies between `t0` and `t1`, from 0 to 1; `t0 < t1`.
pub(super) fn share(t0: i64, t: i64, t1: i64) -> f64 {
    (i128::from(t) - i128::from(t0)) as f64 / (i128::from(t1) - i128::from(t0)) as f64
}
