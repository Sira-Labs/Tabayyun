//! `impute.seasonal` and the seasonal index: the mean of the usable samples at the same phase
//! of a period on the periods around a time.

use super::fill::{fill, interval, Usable};
use super::{invalid, Patch};
use crate::error::Result;
use crate::finding::Window;
use crate::frame::SeriesFrame;

/// Most periods before and after a time the seasonal index is averaged over (`cycles`).
pub(super) const MAX_CYCLES: usize = 60;

/// The mean of the values, held between the smallest and the largest: a sum of huge values
/// rounds past them, the mean lies between them.
fn mean(values: &[f64]) -> Option<f64> {
    let n = values.len() as f64;
    let least = values.iter().copied().fold(f64::INFINITY, f64::min);
    let most = values.iter().copied().fold(f64::NEG_INFINITY, f64::max);
    (!values.is_empty()).then(|| values.iter().map(|v| v / n).sum::<f64>().clamp(least, most))
}

/// The usable samples within half an interval of `t` one to `cycles` periods before and after.
fn references(known: &Usable, t: i64, period: i64, cycles: usize, grid: i64) -> Vec<f64> {
    let tolerance = grid / 2;
    let period = i128::from(period);
    (1..=cycles as i128)
        .flat_map(|k| [-k * period, k * period])
        .filter_map(|shift| i64::try_from(i128::from(t) + shift).ok())
        .filter_map(|at| known.near(at, tolerance))
        .collect()
}

/// The seasonal index at `t`: the mean of the usable samples at the same phase of `period` one
/// to `cycles` periods before and after, or `None` without one.
pub(super) fn index(known: &Usable, t: i64, period: i64, cycles: usize, grid: i64) -> Option<f64> {
    mean(&references(known, t, period, cycles, grid))
}

/// The first time from `t` on at which a seasonal index exists, or `None` when the rest of the
/// range of `i64` holds none: the next usable sample at or after `t + shift − tolerance` for
/// one of the shifts puts its phase in reach.
fn next_index(known: &Usable, t: i64, period: i64, cycles: usize, grid: i64) -> Option<i64> {
    let tolerance = i128::from(grid / 2);
    let period = i128::from(period);
    let range = i128::from(i64::MIN)..=i128::from(i64::MAX);
    let t = i128::from(t);
    (1..=cycles as i128)
        .flat_map(|k| [-k * period, k * period])
        .filter_map(|shift| {
            let from = i64::try_from((t + shift - tolerance).max(*range.start())).ok()?;
            let sample = i128::from(*known.ts.get(known.ts.partition_point(|&u| u < from))?);
            let at = t.max(sample - shift - tolerance).max(range.start() - shift);
            range.contains(&(at + shift)).then_some(at)
        })
        .min()
        .and_then(|at| i64::try_from(at).ok())
}

/// The sampling interval a seasonal operation needs, after checking its parameters: a period
/// that is a positive multiple of the interval and at least two intervals long, and `cycles`
/// from 1 to [`MAX_CYCLES`].
pub(super) fn check(method: &str, raw: &SeriesFrame, period_ns: i64, cycles: usize) -> Result<i64> {
    if !(1..=MAX_CYCLES).contains(&cycles) {
        return Err(invalid(format!("{method}: cycles must be 1 to {MAX_CYCLES}")));
    }
    let Some(grid) = interval(raw) else {
        return Err(invalid(format!("{method} needs the series' sampling interval")));
    };
    if period_ns <= 0 || period_ns % grid != 0 || period_ns / grid < 2 {
        return Err(invalid(format!(
            "{method}: period_ns must be a positive multiple of the sampling interval, at least two intervals"
        )));
    }
    Ok(grid)
}

#[allow(clippy::too_many_arguments)]
pub(super) fn seasonal(
    raw: &SeriesFrame,
    lo: usize,
    hi: usize,
    window: Window,
    period_ns: i64,
    cycles: usize,
    max_gap_ns: Option<i64>,
    known: &Usable,
) -> Result<Patch> {
    let grid = check("impute.seasonal", raw, period_ns, cycles)?;
    if max_gap_ns.is_some_and(|g| g <= 0) {
        return Err(invalid("impute.seasonal: max_gap_ns must be positive"));
    }
    let index_at = |t: i64| index(known, t, period_ns, cycles, grid);
    // The seasonally adjusted value of a usable sample, when its phase has an index.
    let adjusted = |t: i64, v: f64| index_at(t).map(|s| v - s);
    let estimate = |t: i64| -> Option<f64> {
        let s = index_at(t)?;
        // The level between the usable samples around `t`, on the series with the seasonal
        // index removed, when they are close enough; the weighted form stays a number for
        // huge values of opposite sign.
        let level = known.around(t).and_then(|((t0, v0), (t1, v1))| {
            let close = max_gap_ns.is_none_or(|g| i128::from(t1) - i128::from(t0) <= i128::from(g));
            if !close {
                return None;
            }
            let (d0, d1) = (adjusted(t0, v0)?, adjusted(t1, v1)?);
            let share = (t as i128 - t0 as i128) as f64 / (t1 as i128 - t0 as i128) as f64;
            let direct = d0 + (d1 - d0) * share;
            Some(if direct.is_finite() { direct } else { d0 * (1.0 - share) + d1 * share })
        });
        let out = s + level.unwrap_or(0.0);
        out.is_finite().then_some(out)
    };
    let hope = |t: i64| next_index(known, t, period_ns, cycles, grid);
    fill(raw, lo, hi, window, Some(grid), estimate, hope, None)
}
