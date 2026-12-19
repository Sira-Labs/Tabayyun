//! The imputing operations: they fill holes (samples without a usable, finite value) and
//! the timestamps a regular series is missing, and mark what they fill as estimated.

use super::{invalid, usable, Patch, MAX_ADDED};
use crate::error::Result;
use crate::finding::Window;
use crate::frame::SeriesFrame;
use crate::quality::Quality;
use crate::time::{civil_from_days, days_from_civil, is_leap_year, years_after, years_before, NS_PER_DAY};

/// The usable samples of a frame, in time order: what an estimate may build on.
pub(super) struct Usable {
    pub(super) ts: Vec<i64>,
    pub(super) values: Vec<f64>,
}

impl Usable {
    pub(super) fn of(raw: &SeriesFrame) -> Self {
        let keep: Vec<usize> = (0..raw.len()).filter(|&i| usable(raw.values[i], raw.quality[i])).collect();
        Self {
            ts: keep.iter().map(|&i| raw.ts[i]).collect(),
            values: keep.iter().map(|&i| raw.values[i]).collect(),
        }
    }

    /// The last usable sample before `t` and the first after it.
    pub(super) fn around(&self, t: i64) -> Option<((i64, f64), (i64, f64))> {
        let right = self.ts.partition_point(|&u| u <= t);
        let left = self.ts.partition_point(|&u| u < t).checked_sub(1)?;
        (right < self.ts.len())
            .then(|| ((self.ts[left], self.values[left]), (self.ts[right], self.values[right])))
    }

    /// The value of the usable sample nearest to `t`, when it is within `tolerance`.
    pub(super) fn near(&self, t: i64, tolerance: i64) -> Option<f64> {
        let at = self.ts.partition_point(|&u| u < t);
        [at.checked_sub(1), (at < self.ts.len()).then_some(at)]
            .into_iter()
            .flatten()
            .map(|i| (self.ts[i].abs_diff(t), self.values[i]))
            .filter(|(d, _)| *d <= tolerance as u64)
            .min_by_key(|(d, _)| *d)
            .map(|(_, v)| v)
    }
}

/// The series' sampling interval, when it has one.
pub(super) fn interval(raw: &SeriesFrame) -> Option<i64> {
    raw.expected_interval_ns().filter(|g| *g > 0)
}

/// The window's samples with `estimate` applied to every hole, and to every timestamp the
/// series misses inside the window when `grid` gives its interval.
///
/// A timestamp is missing where two neighbouring samples are more than one and a half
/// intervals apart; the missing ones continue the earlier sample's rhythm. The neighbours
/// may lie outside the window, but nothing is added before the first sample of the frame or
/// after its last — except up to the `tail` time, for an operation that needs no sample
/// after the window to fill what lies inside it (`impute.zero`).
///
/// `hope` answers, for a time inside a gap, with the first time from there on at which
/// `estimate` can succeed, or `None` when it cannot anywhere in the rest of the gap. The
/// missing timestamps before that time are counted as unrepaired without being visited, so
/// a gap of years costs only what can be filled in it.
#[allow(clippy::too_many_arguments)]
pub(super) fn fill(
    raw: &SeriesFrame,
    lo: usize,
    hi: usize,
    window: Window,
    grid: Option<i64>,
    estimate: impl Fn(i64) -> Option<f64>,
    hope: impl Fn(i64) -> Option<i64>,
    tail: Option<i64>,
) -> Result<Patch> {
    let mut patch = Patch::default();
    let count = |n: i128| usize::try_from(n).unwrap_or(usize::MAX);
    // The timestamps missing between the samples at `from` and `to`, inside the window. The
    // arithmetic is in i128: the samples may be the whole range of i64 apart.
    let bridge = |patch: &mut Patch, from: i64, to: i64| -> Result<()> {
        let Some(grid) = grid.map(i128::from) else { return Ok(()) };
        let (start, end) = (i128::from(from), i128::from(to));
        if end - start <= grid + grid / 2 {
            return Ok(());
        }
        // On the rhythm of `from`, and not before the window when it starts inside the gap.
        let first = (start + grid).max(i128::from(window.start));
        let mut t = start + (first - start + grid - 1) / grid * grid;
        // Inside the window, and more than half an interval before the next sample.
        let last = (i128::from(window.end) - 1).min(end - grid / 2 - 1);
        while t <= last {
            // `t` lies inside the window, so it is a timestamp.
            let at = t as i64;
            let Some(next) = hope(at).map(i128::from).filter(|h| *h <= last) else {
                patch.unrepaired = patch.unrepaired.saturating_add(count((last - t) / grid + 1));
                break;
            };
            if next > t {
                let skipped = (next - t + grid - 1) / grid;
                patch.unrepaired = patch.unrepaired.saturating_add(count(skipped));
                t += skipped * grid;
                continue;
            }
            match estimate(at) {
                Some(v) => {
                    patch.added += 1;
                    if patch.added > MAX_ADDED {
                        return Err(invalid(format!(
                            "the operation would add more than {MAX_ADDED} samples"
                        )));
                    }
                    patch.push(at, v, Quality::Estimated);
                }
                None => patch.unrepaired = patch.unrepaired.saturating_add(1),
            }
            t += grid;
        }
        Ok(())
    };
    let mut previous = lo.checked_sub(1).map(|i| raw.ts[i]);
    for i in lo..hi {
        if let Some(p) = previous {
            bridge(&mut patch, p, raw.ts[i])?;
        }
        let hole = !usable(raw.values[i], raw.quality[i]);
        match hole.then(|| estimate(raw.ts[i])).flatten() {
            Some(v) => patch.push(raw.ts[i], v, Quality::Estimated),
            None => {
                patch.push(raw.ts[i], raw.values[i], raw.quality[i]);
                patch.unrepaired = patch.unrepaired.saturating_add(usize::from(hole));
            }
        }
        previous = Some(raw.ts[i]);
    }
    let next = raw.ts.get(hi).copied().or(tail);
    if let (Some(p), Some(next)) = (previous, next) {
        bridge(&mut patch, p, next)?;
    }
    Ok(patch)
}

/// The mean of the references found, held between the smallest and the largest of them.
///
/// Shares are summed so that no partial sum leaves the numbers; only the last step can round
/// past the largest value (three times a third of it), and a mean lies between its smallest
/// and largest reference, so it is held there.
fn mean_of(found: &[f64]) -> Option<f64> {
    let n = found.len() as f64;
    let least = found.iter().copied().fold(f64::INFINITY, f64::min);
    let most = found.iter().copied().fold(f64::NEG_INFINITY, f64::max);
    (!found.is_empty()).then(|| found.iter().map(|v| v / n).sum::<f64>().clamp(least, most))
}

/// The holes and missing timestamps the window has left, as `unrepaired`, changing nothing:
/// every hole of the frame inside the window and every timestamp a grid implies between two
/// samples that the frame does not have.
pub(super) fn unrepaired_left(raw: &SeriesFrame, lo: usize, hi: usize, window: Window) -> Result<usize> {
    Ok(fill(raw, lo, hi, window, interval(raw), |_| None, |_| None, None)?.unrepaired)
}

pub(super) fn linear(
    raw: &SeriesFrame,
    lo: usize,
    hi: usize,
    window: Window,
    max_gap_ns: Option<i64>,
    known: &Usable,
) -> Result<Patch> {
    if max_gap_ns.is_some_and(|g| g <= 0) {
        return Err(invalid("impute.linear: max_gap_ns must be positive"));
    }
    // The usable samples around `t`, when there are two and they are close enough.
    let around = |t: i64| {
        known
            .around(t)
            .filter(|((t0, _), (t1, _))| max_gap_ns.is_none_or(|g| *t1 as i128 - *t0 as i128 <= g as i128))
    };
    let estimate = |t: i64| {
        let ((t0, v0), (t1, v1)) = around(t)?;
        let share = (t as i128 - t0 as i128) as f64 / (t1 as i128 - t0 as i128) as f64;
        // The difference of two huge values of opposite sign is not a number any more; the
        // weighted form of the same line always is.
        let direct = v0 + (v1 - v0) * share;
        Some(if direct.is_finite() { direct } else { v0 * (1.0 - share) + v1 * share })
    };
    // Between two neighbouring samples the usable samples around are the same everywhere:
    // either every missing timestamp of the gap can be estimated, or none. `estimate` gives
    // a value whenever `around` does, so `hope` promises nothing it cannot keep.
    let hope = |t: i64| around(t).map(|_| t);
    fill(raw, lo, hi, window, interval(raw), estimate, hope, None)
}

pub(super) fn like_day(
    raw: &SeriesFrame,
    lo: usize,
    hi: usize,
    window: Window,
    days: usize,
    same_weekday: bool,
    known: &Usable,
) -> Result<Patch> {
    if !(1..=60).contains(&days) {
        return Err(invalid("impute.like_day: days must be 1 to 60"));
    }
    let Some(grid) = interval(raw) else {
        return Err(invalid("impute.like_day needs the series' sampling interval"));
    };
    let step = if same_weekday { 7 * NS_PER_DAY } else { NS_PER_DAY };
    let tolerance = i128::from(grid / 2);
    let range = i128::from(i64::MIN)..=i128::from(i64::MAX);
    // How far away, in time, the references of a timestamp lie.
    let shifts = || (1..=days as i128).flat_map(|k| [-k * i128::from(step), k * i128::from(step)]);
    let estimate = |t: i64| {
        let found: Vec<f64> = shifts()
            .filter_map(|shift| i64::try_from(i128::from(t) + shift).ok())
            .filter_map(|at| known.near(at, grid / 2))
            .collect();
        mean_of(&found)
    };
    // A time can be estimated when a usable sample lies within half an interval of the same
    // time some days away, and that time is a timestamp. From `t` on, the first such time
    // for one reference day is where the next usable sample at or after that day's time
    // comes into reach. `estimate` gives a value at exactly those times.
    let hope = |t: i64| -> Option<i64> {
        let t = i128::from(t);
        shifts()
            .filter_map(|shift| {
                let from = i64::try_from((t + shift - tolerance).max(*range.start())).ok()?;
                let sample = i128::from(*known.ts.get(known.ts.partition_point(|&u| u < from))?);
                let at = t.max(sample - shift - tolerance).max(range.start() - shift);
                range.contains(&(at + shift)).then_some(at)
            })
            .min()
            .and_then(|at| i64::try_from(at).ok())
    };
    fill(raw, lo, hi, window, Some(grid), estimate, hope, None)
}

/// The holes and missing timestamps of the window become zero. It needs no sample before or
/// after the window: missing timestamps from the window's start to the first sample the frame
/// has and from its last sample to the window's end are zero too, on that sample's rhythm
/// (no interval: holes only). A window that ends before the frame's first sample is filled to
/// its own bounds: its timestamps continue the first sample's rhythm back from below it.
///
/// A frame with no sample at all — an outage wider than the read margin — has nothing to
/// anchor the grid on: with an interval the window's own start anchors it and the window is
/// filled to its own bounds, since zero needs no reference (spec 057).
pub(super) fn zero(raw: &SeriesFrame, lo: usize, hi: usize, window: Window) -> Result<Patch> {
    let grid = interval(raw);
    if raw.is_empty() {
        let Some(grid) = grid else { return Ok(Patch::default()) };
        let g = i128::from(grid);
        let steps = (i128::from(window.end) - i128::from(window.start) + g - 1) / g;
        let n = usize::try_from(steps).unwrap_or(usize::MAX);
        if n > MAX_ADDED {
            return Err(invalid(format!("the operation would add more than {MAX_ADDED} samples")));
        }
        let mut patch = Patch {
            ts: Vec::with_capacity(n),
            values: vec![0.0; n],
            quality: vec![Quality::Estimated; n],
            unrepaired: 0,
            added: n,
        };
        let mut at = i128::from(window.start);
        for _ in 0..n {
            // `at` lies below `window.end` and both are i64, so it fits.
            patch.ts.push(at as i64);
            at += g;
        }
        return Ok(patch);
    }
    let tail = grid.map(|g| window.end.saturating_add(g));
    let mut patch = fill(raw, lo, hi, window, grid, |_| Some(0.0), Some, tail)?;
    if let (Some(grid), Some(&first)) = (grid, raw.ts.first()) {
        if lo == 0 {
            // The timestamps before the frame's first sample that lie inside the window, on
            // its rhythm: zero needs no sample before them to know what is missing. The count
            // is known before anything is allocated: a window that reaches far back is
            // refused at once, not walked.
            let grid = i128::from(grid);
            let (low, high) = (i128::from(window.start), i128::from(window.end));
            let mut t = i128::from(first) - grid;
            if t >= high {
                // The first sample is at or after the window's end: start at the last grid
                // point below the end on the first sample's rhythm.
                let steps = (t - high) / grid + 1;
                t -= steps * grid;
            }
            if t >= low {
                let n = usize::try_from((t - low) / grid + 1).unwrap_or(usize::MAX);
                if patch.added.saturating_add(n) > MAX_ADDED {
                    return Err(invalid(format!("the operation would add more than {MAX_ADDED} samples")));
                }
                let mut at = t - (n as i128 - 1) * grid;
                let mut joined = Patch {
                    ts: Vec::with_capacity(n),
                    values: vec![0.0; n],
                    quality: vec![Quality::Estimated; n],
                    unrepaired: patch.unrepaired,
                    added: patch.added.saturating_add(n),
                };
                for _ in 0..n {
                    joined.ts.push(at as i64);
                    at += grid;
                }
                joined.ts.extend_from_slice(&patch.ts);
                joined.values.extend_from_slice(&patch.values);
                joined.quality.extend_from_slice(&patch.quality);
                patch = joined;
            }
        }
    }
    Ok(patch)
}

/// The first time a 29 February `years` later can be filled by a sample: for a sample on
/// 28 February, half an interval before its own time of day on the 29th (`years_before`
/// maps 29 February to 28 February in a year without one). A sample within half an interval
/// before 28 February 00:00 reaches 29 February 00:00, and one within half an interval after
/// 1 March 00:00 the last time of the 29th. None when the target year has no 29 February or
/// the sample lies outside that window around 28 February.
fn leap_reach(sample: i64, years: u32, half: i64) -> Option<i64> {
    let (year, _, _) = civil_from_days(sample.div_euclid(NS_PER_DAY));
    let target = year.checked_add(i64::from(years))?;
    let day28 = i128::from(days_from_civil(year, 2, 28)) * i128::from(NS_PER_DAY);
    let offset = i128::from(sample) - day28;
    if !is_leap_year(target)
        || offset < -i128::from(half)
        || offset >= i128::from(NS_PER_DAY) + i128::from(half)
    {
        return None;
    }
    let leaps = i128::from(days_from_civil(target, 2, 29)) * i128::from(NS_PER_DAY);
    let reach = leaps + (offset - i128::from(half)).max(0);
    i64::try_from(reach).ok()
}

/// The 29 February on or after `t`: its year and the instant of its midnight.
fn next_leap_day(t: i64) -> Option<(i64, i64)> {
    let (year, month, day) = civil_from_days(t.div_euclid(NS_PER_DAY));
    let this_year = is_leap_year(year) && (month < 2 || (month == 2 && day <= 29));
    let mut leap = if this_year { year } else { year.checked_add(1)? };
    while !is_leap_year(leap) {
        leap = leap.checked_add(1)?;
    }
    let start = i128::from(days_from_civil(leap, 2, 29)) * i128::from(NS_PER_DAY);
    Some((leap, i64::try_from(start).ok()?))
}

/// The holes and missing timestamps of the window get the usable sample at the same time of
/// day on the same date one to `years` calendar years earlier (29 February becomes 28
/// February in a year without one), or the mean of the years that have one.
///
/// `hope` skips the timestamps of a gap that lie before any reference comes into reach: for
/// each year, the usable sample at or after the time the year earlier of `t` looks at, and
/// the same date that many years later than half an interval before that sample. A gap with
/// no reference anywhere near it is counted without being walked.
pub(super) fn previous_year(
    raw: &SeriesFrame,
    lo: usize,
    hi: usize,
    window: Window,
    years: usize,
    known: &Usable,
) -> Result<Patch> {
    if !(1..=super::MAX_YEARS).contains(&years) {
        return Err(invalid(format!("impute.previous_year: years must be 1 to {}", super::MAX_YEARS)));
    }
    let Some(grid) = interval(raw) else {
        return Err(invalid("impute.previous_year needs the series' sampling interval"));
    };
    let years = years as u32;
    let estimate = |t: i64| {
        let found: Vec<f64> = (1..=years)
            .filter_map(|k| years_before(t, k))
            .filter_map(|at| known.near(at, grid / 2))
            .collect();
        mean_of(&found)
    };
    let half = grid / 2;
    let hope = |t: i64| -> Option<i64> {
        let next_leap = next_leap_day(t);
        (1..=years)
            .filter_map(|k| {
                let shifted = years_before(t, k)?;
                let from = shifted.saturating_sub(half);
                let at = known.ts.partition_point(|&u| u < from);
                let mut reach =
                    known.ts.get(at).and_then(|&sample| years_after(sample.saturating_sub(half), k));
                // A 29 February ahead of `t` looks at 28 February `k` years earlier. Every
                // sample of that 28 February reaches its own hour of the 29th, so the first
                // one gives the first time the 29th can be filled for this `k`
                // (years_before is not monotone across the leap). A sample within half an
                // interval before 28 February 00:00 reaches 29 February 00:00, so the
                // search starts half an interval before the day, not at it.
                if let Some((leap, _)) = next_leap {
                    if let Some(reference) = leap.checked_sub(i64::from(k)) {
                        if !is_leap_year(reference) {
                            let day28 =
                                i128::from(days_from_civil(reference, 2, 28)) * i128::from(NS_PER_DAY);
                            if let Ok(day28) = i64::try_from(day28) {
                                let first = day28.saturating_sub(half);
                                let i = known.ts.partition_point(|&u| u < first);
                                if let Some(&sample) = known.ts.get(i) {
                                    if let Some(r) = leap_reach(sample, k, half) {
                                        let r = r.max(t);
                                        reach = Some(reach.map_or(r, |x| x.min(r)));
                                    }
                                }
                            }
                        }
                    }
                }
                Some(t.max(reach?))
            })
            .min()
    };
    fill(raw, lo, hi, window, Some(grid), estimate, hope, None)
}
