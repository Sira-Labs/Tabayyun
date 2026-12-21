//! `impute.clear_sky` (spec 066): holes and missing timestamps of a PV plant's power, or of an
//! irradiance, get the clear-sky curve of the site at the level the series has there.
//!
//! The curve is Haurwitz' irradiance on a horizontal plane. What it does not know (tilt,
//! orientation, the plant's size, shading at that hour) is in the ratio of the series to the
//! curve at the same time on the neighbouring days; what the weather of the day does is in
//! the ratio of the day's own samples to that shape.

use super::fill::{fill, interval, Usable};
use super::reference::{first_estimable, Profile};
use super::{invalid, Patch};
use crate::error::Result;
use crate::finding::Window;
use crate::frame::SeriesFrame;
use crate::solar::{haurwitz_ghi, longitude_offset_ns, position, solar_day, solar_noon};
use crate::time::NS_PER_DAY;
use std::cell::RefCell;
use std::collections::{BTreeSet, HashMap};

/// Clear-sky irradiance on a horizontal plane, in W/m², from which the sun counts as up.
pub const MIN_CLEAR_SKY: f64 = 20.0;

/// The share of a day's shape its own usable samples must carry to set the day's level.
pub const MIN_DAY_SHARE: f64 = 0.2;

/// The highest level of a day against its neighbours.
pub const MAX_LEVEL: f64 = 3.0;

/// How many days in a row the search for the next night goes on with the sun up at its
/// lowest: more than the longest polar day.
const MAX_POLAR_DAYS: usize = 400;

/// Where the series is measured.
#[derive(Clone, Copy)]
struct Site {
    lat: f64,
    lon: f64,
}

impl Site {
    /// The clear-sky irradiance at `t` when the sun is up there, None when it is down.
    fn lit(self, t: i64) -> Option<f64> {
        let clear = haurwitz_ghi(position(t, self.lat, self.lon).cos_zenith);
        (clear >= MIN_CLEAR_SKY).then_some(clear)
    }

    /// The first time after `t` at which the sun is at its lowest: half a day after it
    /// crossed the meridian.
    fn next_low(self, t: i64) -> Option<i64> {
        [-NS_PER_DAY, 0, NS_PER_DAY]
            .into_iter()
            .filter_map(|shift| solar_noon(t.checked_add(shift)?, self.lon).checked_add(NS_PER_DAY / 2))
            .find(|low| *low > t)
    }

    /// The first time after `t`, at which the sun is up, at which it is down. None when it
    /// does not set within [`MAX_POLAR_DAYS`] or time ends first.
    ///
    /// From a time with the sun up to the night's lowest point the sun sets once, so the
    /// time is found by halving. Where the sun only grazes the limit around its lowest point
    /// (the edge of the polar day) a night of a few minutes can be missed; its timestamps
    /// are then counted as unrepaired, nothing wrong is written.
    fn next_dark(self, t: i64) -> Option<i64> {
        let mut from = t;
        for _ in 0..MAX_POLAR_DAYS {
            let low = self.next_low(from)?;
            if self.lit(low).is_none() {
                let (mut up, mut down) = (from, low);
                while down - up > 1 {
                    let middle = up + (down - up) / 2;
                    if self.lit(middle).is_some() {
                        up = middle;
                    } else {
                        down = middle;
                    }
                }
                return Some(down);
            }
            from = low;
        }
        None
    }
}

/// The usable samples at which the sun is up, in time order.
struct Lit {
    /// Their times, and their values as shares of the clear-sky irradiance there.
    ratios: Usable,
    values: Vec<f64>,
    clear: Vec<f64>,
}

impl Lit {
    fn of(known: &Usable, site: Site) -> Self {
        let mut lit = Self {
            ratios: Usable { ts: Vec::new(), values: Vec::new() },
            values: Vec::new(),
            clear: Vec::new(),
        };
        for (&t, &value) in known.ts.iter().zip(&known.values) {
            if let Some(clear) = site.lit(t) {
                lit.ratios.ts.push(t);
                // At least 20 below a finite value: the ratio is a number in any unit.
                lit.ratios.values.push(value / clear);
                lit.values.push(value);
                lit.clear.push(clear);
            }
        }
        lit
    }

    /// The indices of the samples in `[from, to)`.
    fn between(&self, from: i128, to: i128) -> std::ops::Range<usize> {
        let ts = &self.ratios.ts;
        ts.partition_point(|&u| i128::from(u) < from)..ts.partition_point(|&u| i128::from(u) < to)
    }
}

/// The estimate's parts that are the same for every timestamp of a call.
struct Model<'a> {
    site: Site,
    grid: i64,
    days: usize,
    lit: &'a Lit,
    /// The mean ratio of the neighbouring days at the same time.
    ratio: Profile<'a>,
    /// The level of every solar day asked for so far.
    levels: RefCell<HashMap<i64, f64>>,
}

impl Model<'_> {
    /// `S(t)`: the clear-sky irradiance `clear` at `t` times the neighbours' ratio there.
    /// None without a neighbour, and when the product is not a number.
    fn shape(&self, t: i64, clear: f64) -> Option<f64> {
        Some(clear * self.ratio.at(t)?).filter(|s| s.is_finite())
    }

    /// The level of solar day `day`, kept once computed.
    fn level(&self, day: i64) -> f64 {
        if let Some(&level) = self.levels.borrow().get(&day) {
            return level;
        }
        let level = self.level_of(day);
        self.levels.borrow_mut().insert(day, level);
        level
    }

    /// `A` of spec 066: the day's usable samples against their shape, when they carry enough
    /// of the day's shape; otherwise 1.
    fn level_of(&self, day: i64) -> f64 {
        let start = i128::from(day) * i128::from(NS_PER_DAY) - i128::from(longitude_offset_ns(self.site.lon));
        let end = start + i128::from(NS_PER_DAY);
        let own = self.lit.between(start, end);
        let times = self.lit.ratios.ts[own.clone()].iter().zip(&self.lit.clear[own.clone()]);
        let seen: Vec<(f64, f64)> = times
            .zip(&self.lit.values[own])
            .filter_map(|((&t, &clear), &value)| Some((value, self.shape(t, clear)?)))
            .collect();
        if seen.is_empty() {
            return 1.0;
        }
        let whole = self.day_shapes(start);
        // The sums as shares of the largest term, so that they are numbers in any unit.
        let unit = seen.iter().flat_map(|(v, s)| [v.abs(), s.abs()]).chain(whole.iter().map(|s| s.abs()));
        let unit = unit.fold(0.0f64, f64::max);
        if unit <= 0.0 {
            return 1.0;
        }
        let values: f64 = seen.iter().map(|(v, _)| v / unit).sum();
        let shapes: f64 = seen.iter().map(|(_, s)| s / unit).sum();
        let all: f64 = whole.iter().map(|s| s / unit).sum();
        if !(all > 0.0 && shapes >= MIN_DAY_SHARE * all) {
            return 1.0;
        }
        let level = values / shapes;
        if level.is_finite() {
            level.clamp(0.0, MAX_LEVEL)
        } else {
            1.0
        }
    }

    /// `S` at every point of the day's sampling grid (from the day's start, one interval
    /// apart) that has one.
    ///
    /// Only a grid point within half an interval of a neighbouring day's sample, moved to
    /// this day, can have a shape. Those are collected from the samples, so that a day costs
    /// what its neighbours hold and not what its grid holds.
    fn day_shapes(&self, start: i128) -> Vec<f64> {
        let (grid, day) = (i128::from(self.grid), i128::from(NS_PER_DAY));
        let (tolerance, points) = (grid / 2, (day + grid - 1) / grid);
        let mut candidates = BTreeSet::new();
        for shift in (1..=self.days as i128).flat_map(|k| [-k * day, k * day]) {
            let near = self.lit.between(start + shift - tolerance, start + day + shift + tolerance + 1);
            for &sample in &self.lit.ratios.ts[near] {
                let below = (i128::from(sample) - shift - start).div_euclid(grid);
                candidates.extend([below, below + 1].into_iter().filter(|j| (0..points).contains(j)));
            }
        }
        candidates
            .into_iter()
            .filter_map(|j| i64::try_from(start + j * grid).ok())
            .filter_map(|t| self.shape(t, self.site.lit(t)?))
            .collect()
    }
}

pub(super) fn clear_sky(
    raw: &SeriesFrame,
    lo: usize,
    hi: usize,
    window: Window,
    days: usize,
    known: &Usable,
) -> Result<Patch> {
    if !(1..=60).contains(&days) {
        return Err(invalid("impute.clear_sky: days must be 1 to 60"));
    }
    let Some(grid) = interval(raw) else {
        return Err(invalid("impute.clear_sky needs the series' sampling interval"));
    };
    // A reference a day away must not be the timestamp's own neighbour.
    if i128::from(grid) * 2 > i128::from(NS_PER_DAY) {
        return Err(invalid("impute.clear_sky needs a sampling interval of at most half a day"));
    }
    let Some((lat, lon)) = raw.meta.location() else {
        return Err(invalid("impute.clear_sky needs the series' location (latitude and longitude)"));
    };
    let site = Site { lat, lon };
    let lit = Lit::of(known, site);
    let ratio = Profile::new(&lit.ratios, "impute.clear_sky", Some(grid), NS_PER_DAY, days)?;
    let model = Model { site, grid, days, lit: &lit, ratio, levels: RefCell::new(HashMap::new()) };
    // The plant's capacity and the series' physical maximum, when the metadata has them.
    let top = [raw.meta.capacity(), raw.meta.physical_limits().1]
        .into_iter()
        .flatten()
        .filter(|m| m.is_finite())
        .fold(f64::INFINITY, f64::min);
    let estimate = |t: i64| {
        let Some(clear) = site.lit(t) else { return Some(0.0) };
        let shape = model.shape(t, clear)?;
        let value = model.level(solar_day(t, lon)) * shape;
        value.is_finite().then(|| value.min(top).max(0.0))
    };
    // A time can be estimated when the sun is down there, or when a neighbouring day has a
    // usable sample with the sun up within half an interval of the same time. With the sun
    // up and no neighbour, the first such time is the earlier of the next neighbour that
    // comes into reach and the next night.
    let hope = |t: i64| {
        let reach = |u: i64| {
            if site.lit(u).is_none() {
                return Some(u);
            }
            let neighbour = model.ratio.hope(u);
            if neighbour == Some(u) {
                return neighbour;
            }
            match (neighbour, site.next_dark(u)) {
                (Some(neighbour), Some(night)) => Some(neighbour.min(night)),
                (neighbour, night) => neighbour.or(night),
            }
        };
        first_estimable(t, grid, reach, estimate)
    };
    fill(raw, lo, hi, window, Some(grid), estimate, hope, None)
}
