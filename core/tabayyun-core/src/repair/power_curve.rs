//! `impute.power_curve` (spec 066): holes and missing timestamps of a turbine's power get the
//! turbine's own power curve at the wind speed there.
//!
//! The curve is made as check 30 makes it (spec 044): the usable power samples with a wind
//! speed at their time, binned by wind speed, the median power of every bin that has enough
//! of them. The medians leave out the stopped and derated points unless they are most of a
//! bin.

use super::fill::{fill, interval, Usable};
use super::reference::{between, first_estimable};
use super::{invalid, Patch};
use crate::error::Result;
use crate::finding::Window;
use crate::frame::SeriesFrame;
use crate::profile::quantile_f64;
use std::collections::BTreeMap;

/// The parameters of `impute.power_curve`.
#[derive(Debug, Clone, Copy)]
pub(super) struct Params {
    /// Width of a wind-speed bin, m/s.
    pub bin_width: f64,
    /// Pairs of power and wind speed a bin needs to have a centre.
    pub min_bin: usize,
}

/// The largest number of a bin: up to here a bin and its neighbours are whole numbers.
const MAX_BIN: f64 = 4_503_599_627_370_496.0;

/// A turbine's power curve: the centre of every wind-speed bin that has one.
struct Curve {
    width: f64,
    /// `(bin, median power)` in the order of the bins.
    centres: Vec<(i64, f64)>,
}

impl Curve {
    /// The curve of the pairs `(wind speed, power)`.
    fn of(pairs: impl Iterator<Item = (f64, f64)>, params: Params) -> Self {
        let mut curve = Self { width: params.bin_width, centres: Vec::new() };
        let mut by_bin: BTreeMap<i64, Vec<f64>> = BTreeMap::new();
        for (speed, power) in pairs {
            if let Some(bin) = curve.bin(speed) {
                by_bin.entry(bin).or_default().push(power);
            }
        }
        for (bin, mut powers) in by_bin {
            if powers.len() >= params.min_bin {
                powers.sort_by(f64::total_cmp);
                curve.centres.push((bin, quantile_f64(&powers, 0.5)));
            }
        }
        curve
    }

    /// The bin of a wind speed; None for a speed so far out that its bin has no number.
    fn bin(&self, speed: f64) -> Option<i64> {
        let bin = (speed / self.width).floor();
        (bin.abs() <= MAX_BIN).then_some(bin as i64)
    }

    fn centre(&self, bin: i64) -> Option<f64> {
        self.centres.binary_search_by_key(&bin, |c| c.0).ok().map(|i| self.centres[i].1)
    }

    /// The curve at a wind speed: on the line between the centre of the speed's bin and the
    /// centre of the neighbouring bin on the speed's side of the bin's middle; the bin's own
    /// centre when that neighbour has none. None when the speed's bin has no centre: the
    /// curve is not extended.
    fn at(&self, speed: f64) -> Option<f64> {
        let own = self.bin(speed)?;
        let centre = self.centre(own)?;
        // How far into its bin the speed lies, 0 to 1.
        let within = speed / self.width - own as f64;
        let (neighbour, share) =
            if within >= 0.5 { (own + 1, within - 0.5) } else { (own - 1, 0.5 - within) };
        Some(self.centre(neighbour).map_or(centre, |next| between(centre, next, share)))
    }
}

pub(super) fn power_curve(
    raw: &SeriesFrame,
    lo: usize,
    hi: usize,
    window: Window,
    params: Params,
    known: &Usable,
    wind_speed: Option<&SeriesFrame>,
) -> Result<Patch> {
    if !(params.bin_width.is_finite() && params.bin_width > 0.0) {
        return Err(invalid("impute.power_curve: bin_width must be a number above 0"));
    }
    if params.min_bin == 0 {
        return Err(invalid("impute.power_curve: min_bin must be at least 1"));
    }
    let Some(grid) = interval(raw) else {
        return Err(invalid("impute.power_curve needs the series' sampling interval"));
    };
    let Some(wind_speed) = wind_speed else {
        return Err(invalid("impute.power_curve needs the wind speed of the turbine"));
    };
    if !wind_speed.is_sorted() {
        return Err(invalid("impute.power_curve: the wind-speed frame must be sorted by time"));
    }
    let wind = Usable::of(wind_speed);
    let tolerance = grid / 2;
    let pairs =
        known.ts.iter().zip(&known.values).filter_map(|(&t, &power)| Some((wind.near(t, tolerance)?, power)));
    let curve = Curve::of(pairs, params);
    let (least, most) = raw.meta.physical_limits();
    let held = |v: f64| {
        let v = least.filter(|m| m.is_finite()).map_or(v, |m| v.max(m));
        most.filter(|m| m.is_finite()).map_or(v, |m| v.min(m))
    };
    let estimate = |t: i64| curve.at(wind.near(t, tolerance)?).filter(|v| v.is_finite()).map(held);
    // The times of the usable wind-speed samples at whose speed the curve has a value, in
    // time order: the only samples an estimate can come from.
    let covered: Vec<i64> = wind
        .ts
        .iter()
        .zip(&wind.values)
        .filter(|(_, &speed)| curve.at(speed).is_some_and(f64::is_finite))
        .map(|(&t, _)| t)
        .collect();
    // A time can be estimated when the usable wind-speed sample nearest to it lies within
    // half an interval and the curve has a value at its speed. From `t` on, the first such
    // time is at the earliest where the next covered sample at or after `t` comes into
    // reach: one search, however many samples with a speed the curve does not cover lie
    // before it. Where a nearer sample without a value stands in the way, the estimate
    // fails there and the search goes on from the gap's next timestamp.
    let hope = |t: i64| {
        let reach = |u: i64| {
            let from = u.saturating_sub(tolerance);
            let sample = *covered.get(covered.partition_point(|&w| w < from))?;
            Some(u.max(sample.saturating_sub(tolerance)))
        };
        first_estimable(t, grid, reach, estimate)
    };
    fill(raw, lo, hi, window, Some(grid), estimate, hope, None)
}
