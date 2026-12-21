//! `energy.pv.time_shift` — stretches in which a series' daily curve is shifted in time
//! against the sun (catalogue #28, spec 043, ADR-0022).
//!
//! For a PV power or irradiance series at a site with latitude and longitude. A wrong time
//! zone moves the whole curve by hours; timestamps that follow a clock with daylight-saving
//! time move it by one hour for half of the year.
//!
//! 1. Days are solar days of the site: UTC days shifted by `longitude / 15` hours, so that
//!    the night, not the curve, lies at the day's ends wherever the site is.
//! 2. A day is judged when the series' expected interval is at most 30 minutes, its maximum
//!    is above 0, at least 90 % of the samples between its first and last sample above
//!    `threshold` × the maximum are there, and each of the two has a neighbour at or below
//!    the threshold to interpolate the crossing to.
//! 3. The middle between the two crossings minus the modelled solar noon is the day's offset
//!    in minutes (positive: the curve is late).
//! 4. Days further than `zscore_cutoff` robust sigmas from the median of the 15 days around
//!    them are left out (clouds on one edge of the day). On the remaining offsets PELT with
//!    the cost "squared deviations from the segment's mean" finds the changepoints, with the
//!    penalty `penalty × σ̂² × ln(n)` and segments of at least `min_days` days.
//! 5. A segment whose median offset is at least `shift_min` is a shifted stretch (`dst`: about
//!    an hour for 120 to 250 days beside an unshifted stretch; else `time_zone` from 45
//!    minutes on; else `other`); two
//!    neighbouring shifted stretches whose offsets differ by less than `shift_min` are one
//!    (changepoints set by days the outlier rule kept do not cut a stretch). Each gives one
//!    finding over its days.

use super::changepoint::pelt_l2;
use super::irradiance_limits::is_irradiance_unit;
use super::{duration_param, expected_interval, metric, Check, CheckContext, CheckOutput};
use crate::error::{Error, Result};
use crate::finding::{Dimension, Finding, Severity, Window};
use crate::frame::SeriesFrame;
use crate::profile::median_mad;
use crate::solar;
use crate::time::{format_utc, NS_PER_DAY, NS_PER_MIN};
use serde::{Deserialize, Serialize};

pub const ID: &str = "energy.pv.time_shift";
/// Why the check did not run on a series whose unit is neither power nor irradiance.
pub const NOT_PV: &str = "not a PV or irradiance series";
const POWER_UNITS: &[&str] = &["w", "kw", "mw", "gw"];
/// Coarsest cadence at which a day's edges can be placed.
const MAX_INTERVAL: i64 = 30 * NS_PER_MIN;
/// Share of the samples between a day's first and last daylight sample that must be there.
const MIN_COVERAGE: f64 = 0.9;
/// Days on each side of a day whose median its offset is compared with (15 days in all).
const ROLLING_HALF: i64 = 7;
/// Smallest scatter of the daily offsets that is assumed, in minutes: a series without any
/// noise would otherwise make every day an outlier and every wiggle a changepoint.
const SIGMA_FLOOR: f64 = 1.0;
/// `dst`: an offset this close to one hour, for a stretch this long, in days.
const DST_TOLERANCE: f64 = 15.0;
const DST_DAYS: std::ops::RangeInclusive<i64> = 120..=250;
/// `time_zone`: an offset of at least this many minutes that is no daylight-saving period.
const ZONE_MIN: f64 = 45.0;

#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(default)]
pub struct TimeShift {
    /// Smallest offset of a stretch that is reported.
    pub shift_min: String,
    /// Days whose offset is further than this from the 15-day rolling median (robust z) are
    /// left out.
    pub zscore_cutoff: f64,
    /// Share of a day's maximum above which it is daylight.
    pub threshold: f64,
    /// Shortest stretch, in days.
    pub min_days: usize,
    /// Changepoint penalty, in units of σ̂²·ln(n).
    pub penalty: f64,
    pub severity: Severity,
}

impl Default for TimeShift {
    fn default() -> Self {
        Self {
            shift_min: "30m".into(),
            zscore_cutoff: 2.0,
            threshold: 0.05,
            min_days: 5,
            penalty: 3.0,
            severity: Severity::Critical,
        }
    }
}

/// A stretch of days between two changepoints.
#[derive(Debug, Clone, Copy, PartialEq)]
struct Segment {
    first_day: i64,
    last_day: i64,
    /// Median offset of its days, minutes.
    offset: f64,
    /// Days of the stretch that were judged and kept.
    judged: usize,
}

impl Segment {
    fn days(&self) -> i64 {
        self.last_day - self.first_day + 1
    }
}

/// Whether the series is PV power or irradiance as far as its unit says.
fn is_pv(frame: &SeriesFrame) -> bool {
    let unit = frame.meta.unit.as_deref();
    is_irradiance_unit(unit)
        || unit.is_some_and(|u| POWER_UNITS.contains(&u.trim().to_ascii_lowercase().as_str()))
}

/// The offset of each judged solar day in minutes, in day order.
fn daily_offsets(f: &SeriesFrame, lon: f64, interval: i64, threshold: f64) -> Vec<(i64, f64)> {
    let usable = |i: usize| f.values[i].is_finite() && f.quality[i].is_usable();
    // Two samples are neighbours when no more than one and a half intervals apart.
    let near = |a: usize, b: usize| f.ts[a].abs_diff(f.ts[b]) <= (interval as u64) + (interval as u64) / 2;
    let mut out = Vec::new();
    let mut s = 0;
    while s < f.len() {
        let day = solar::solar_day(f.ts[s], lon);
        let mut e = s + 1;
        while e < f.len() && solar::solar_day(f.ts[e], lon) == day {
            e += 1;
        }
        let (from, to) = (s, e);
        s = e;
        let max = (from..to).filter(|&i| usable(i)).map(|i| f.values[i]).fold(f64::MIN, f64::max);
        if max <= 0.0 {
            continue; // also a day without usable samples
        }
        let level = threshold * max;
        let light = |i: &usize| usable(*i) && f.values[*i] > level;
        let (Some(first), Some(last)) = ((from..to).find(light), (from..to).rev().find(light)) else {
            continue;
        };
        // The samples the two edges are interpolated to: the one before the first and the one
        // after the last daylight sample, wherever the day ends.
        let (Some(before), Some(after)) = (first.checked_sub(1), Some(last + 1).filter(|&i| i < f.len()))
        else {
            continue;
        };
        let dark = |i: usize, edge: usize| usable(i) && near(i, edge) && f.values[i] <= level;
        if !(dark(before, first) && dark(after, last)) {
            continue;
        }
        // Timestamps relative to the day's start, as floats: differences of `i64` first.
        let start = solar::solar_day_start(day, lon);
        let rel = |t: i64| (i128::from(t) - i128::from(start)) as f64;
        let expected = (rel(f.ts[last]) - rel(f.ts[first])) / interval as f64 + 1.0;
        let present = (first..=last).filter(|&i| usable(i)).count() as f64;
        if present < MIN_COVERAGE * expected {
            continue;
        }
        // Linear interpolation between a dark sample `a` and a daylight sample `b`.
        let crossing = |a: usize, b: usize| {
            let share = (level - f.values[a]) / (f.values[b] - f.values[a]);
            rel(f.ts[a]) + share * (rel(f.ts[b]) - rel(f.ts[a]))
        };
        let middle = (crossing(before, first) + crossing(after, last)) / 2.0;
        let noon = rel(solar::solar_noon(start.saturating_add(NS_PER_DAY / 2), lon));
        out.push((day, (middle - noon) / NS_PER_MIN as f64));
    }
    out
}

/// The days that are no outliers among the 15 days around them.
fn without_outliers(days: &[(i64, f64)], cutoff: f64) -> Vec<(i64, f64)> {
    let mut kept = Vec::with_capacity(days.len());
    let (mut lo, mut hi) = (0, 0);
    for &(day, offset) in days {
        while days[lo].0 < day - ROLLING_HALF {
            lo += 1;
        }
        while hi < days.len() && days[hi].0 <= day + ROLLING_HALF {
            hi += 1;
        }
        let around: Vec<f64> = days[lo..hi].iter().map(|d| d.1).collect();
        let keep = match median_mad(&around) {
            Some((median, mad)) => (offset - median).abs() <= cutoff * (1.4826 * mad).max(SIGMA_FLOOR),
            None => true,
        };
        if keep {
            kept.push((day, offset));
        }
    }
    kept
}

/// The stretches between the changepoints of the kept days' offsets. Neighbours that are
/// both shifted (at least `shift_min` minutes) by nearly the same (less than `shift_min`
/// apart) are one stretch.
fn segments(kept: &[(i64, f64)], penalty: f64, min_days: usize, shift_min: f64) -> Vec<Segment> {
    if kept.len() < min_days.max(1) {
        return Vec::new();
    }
    let x: Vec<f64> = kept.iter().map(|d| d.1).collect();
    // σ̂ from the median absolute first difference: a step moves one difference only.
    let steps: Vec<f64> = x.windows(2).map(|w| (w[1] - w[0]).abs()).collect();
    let sigma = median_mad(&steps).map_or(0.0, |(median, _)| median / (0.6745 * std::f64::consts::SQRT_2));
    let sigma = sigma.max(SIGMA_FLOOR);
    let penalty = penalty * sigma * sigma * (x.len() as f64).ln();
    let mut bounds = vec![0];
    bounds.extend(pelt_l2(&x, penalty, min_days.max(1)));
    bounds.push(x.len());
    let segment = |from: usize, to: usize| Segment {
        first_day: kept[from].0,
        last_day: kept[to - 1].0,
        offset: median_mad(&x[from..to]).map_or(0.0, |(median, _)| median),
        judged: to - from,
    };
    // (start index, segment), so that a merged stretch takes the median of all its days.
    let mut out: Vec<(usize, Segment)> = Vec::new();
    for w in bounds.windows(2).filter(|w| w[1] > w[0]) {
        let next = segment(w[0], w[1]);
        match out.last_mut() {
            Some((from, last))
                if last.offset.abs() >= shift_min
                    && next.offset.abs() >= shift_min
                    && (last.offset - next.offset).abs() < shift_min =>
            {
                *last = segment(*from, w[1]);
            }
            _ => out.push((w[0], next)),
        }
    }
    out.into_iter().map(|(_, s)| s).collect()
}

/// What an offset looks like: `dst`, `time_zone` or `other` (spec 043, behaviour 7).
fn pattern(segment: &Segment, unshifted_neighbour: bool) -> &'static str {
    let size = segment.offset.abs();
    if (size - 60.0).abs() <= DST_TOLERANCE && DST_DAYS.contains(&segment.days()) && unshifted_neighbour {
        return "dst";
    }
    if size >= ZONE_MIN {
        "time_zone"
    } else {
        "other"
    }
}

/// Minutes in plain words: `45 minutes`, `1 hour`, `2 hours 5 minutes`.
fn words(minutes: f64) -> String {
    let total = minutes.abs().round() as i64;
    let (h, m) = (total / 60, total % 60);
    let plural = |n: i64, unit: &str| format!("{n} {unit}{}", if n == 1 { "" } else { "s" });
    match (h, m) {
        (0, m) => plural(m, "minute"),
        (h, 0) => plural(h, "hour"),
        (h, m) => format!("{} {}", plural(h, "hour"), plural(m, "minute")),
    }
}

impl TimeShift {
    /// The smallest reported offset in minutes.
    /// Needs no series: the registry calls it when the check is built, so that a
    /// configuration the check would refuse is not saved.
    pub(crate) fn validate(&self) -> Result<f64> {
        let invalid = |reason: &str| Error::InvalidParams { check: ID.into(), reason: reason.into() };
        let shift_min = duration_param(ID, "shift_min", &self.shift_min)?;
        if shift_min <= 0 {
            return Err(invalid("shift_min must be above 0"));
        }
        if !(self.zscore_cutoff.is_finite() && self.zscore_cutoff > 0.0) {
            return Err(invalid("zscore_cutoff must be a number above 0"));
        }
        if !(self.threshold > 0.0 && self.threshold < 1.0) {
            return Err(invalid("threshold must be above 0 and below 1"));
        }
        if self.min_days == 0 {
            return Err(invalid("min_days must be at least 1"));
        }
        if !(self.penalty.is_finite() && self.penalty >= 0.0) {
            return Err(invalid("penalty must be a number of 0 or more"));
        }
        Ok(shift_min as f64 / NS_PER_MIN as f64)
    }
}

impl Check for TimeShift {
    fn id(&self) -> &'static str {
        ID
    }
    fn dimension(&self) -> Dimension {
        Dimension::Integrity
    }
    fn default_severity(&self) -> Severity {
        self.severity
    }

    fn run(&self, frame: &SeriesFrame, ctx: &CheckContext) -> Result<CheckOutput> {
        let shift_min = self.validate()?;
        let mut out = CheckOutput::default();
        if !is_pv(frame) {
            out.skipped.push((ID.into(), NOT_PV.into()));
            return Ok(out);
        }
        let Some((lat, lon)) = frame.meta.location() else {
            return Err(Error::MissingMetadata { check: ID.into(), field: "latitude" });
        };
        let (f, _) = frame.normalized();
        let Some(interval) = expected_interval(&f, ctx).filter(|i| (1..=MAX_INTERVAL).contains(i)) else {
            return Ok(out);
        };
        let days = daily_offsets(&f, lon, interval, self.threshold);
        // Without the product: `min_days` is any `usize`.
        if days.len() / 2 < self.min_days {
            return Ok(out);
        }
        for &(day, offset) in &days {
            let ts = solar::solar_day_start(day, lon);
            out.metrics.push(metric(ID, &f, "solar_noon_offset_minutes", ts, offset));
        }
        let kept = without_outliers(&days, self.zscore_cutoff);
        let found = segments(&kept, self.penalty, self.min_days, shift_min);
        let unshifted = |s: Option<&Segment>| s.is_some_and(|s| s.offset.abs() < shift_min);
        for (k, segment) in found.iter().enumerate().filter(|(_, s)| s.offset.abs() >= shift_min) {
            let neighbour =
                unshifted(k.checked_sub(1).and_then(|p| found.get(p))) || unshifted(found.get(k + 1));
            let pattern = pattern(segment, neighbour);
            let window = Window::new(
                solar::solar_day_start(segment.first_day, lon),
                solar::solar_day_start(segment.last_day.saturating_add(1), lon),
            );
            let in_span =
                days.iter().filter(|d| (segment.first_day..=segment.last_day).contains(&d.0)).count();
            let reading = match pattern {
                "dst" => "one hour for the length of a summer or a winter, as timestamps that follow a \
                          clock with daylight-saving time give it"
                    .to_string(),
                "time_zone" => "as a wrong time zone gives it".to_string(),
                _ => "too little for a time zone or a daylight-saving period".to_string(),
            };
            let summary = format!(
                "The daily curve is {} {} against the sun from {} to {} ({} days): {reading}",
                words(segment.offset),
                if segment.offset > 0.0 { "late" } else { "early" },
                format_utc(window.start),
                format_utc(window.end),
                segment.days(),
            );
            out.findings.push(Finding::new(
                ID,
                &f.meta.id,
                Dimension::Integrity,
                self.severity,
                window,
                ctx.window.overlap_fraction(&window),
                summary,
                serde_json::json!({
                    "offset_minutes": segment.offset, "days": segment.days(),
                    "from": window.start, "to": window.end, "pattern": pattern,
                    "shift_min_minutes": shift_min, "latitude": lat, "longitude": lon,
                    "days_judged": segment.judged, "days_left_out": in_span - segment.judged,
                }),
            ));
        }
        Ok(out)
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::frame::SeriesMeta;
    use crate::synth::Rng;
    use crate::time::{NS_PER_HOUR, NS_PER_SEC};

    const T0: i64 = 1_672_531_200 * NS_PER_SEC; // 2023-01-01T00:00Z
    const STEP: i64 = 15 * NS_PER_MIN;
    const LAT: f64 = 37.0;
    /// The solar day of `T0` at Greenwich; day `k` of the year is `DAY0 + k`.
    const DAY0: i64 = 19_358;

    /// `days` of quarter-hourly PV power (kW) from `T0` at longitude `lon`: a clear-sky curve
    /// read at the recorded timestamp minus `late(k)`, where `k` counts the site's solar
    /// days from `DAY0`. With `clouds`, the curve is dimmed on a third of the days from one
    /// edge towards noon (a cloudy morning or evening), and every day has a height of its own.
    fn plant(lon: f64, days: usize, late: impl Fn(i64) -> i64, clouds: Option<u64>) -> SeriesFrame {
        let n = days * 96;
        let ts: Vec<i64> = (0..n as i64).map(|i| T0 + i * STEP).collect();
        // Per solar day: (height of the day, edge that is dimmed, how far towards noon).
        let mut rng = Rng::new(clouds.unwrap_or(0));
        let weather: Vec<(f64, f64, f64)> = (0..days + 2)
            .map(|_| {
                let (height, side, depth) = (rng.uniform(), rng.uniform(), rng.uniform());
                if clouds.is_none() {
                    (1.0, 0.0, 0.0)
                } else if side < 1.0 / 6.0 {
                    (0.4 + 0.6 * height, -1.0, 0.2 + 0.4 * depth)
                } else if side < 1.0 / 3.0 {
                    (0.4 + 0.6 * height, 1.0, 0.2 + 0.4 * depth)
                } else {
                    (0.4 + 0.6 * height, 0.0, 0.0)
                }
            })
            .collect();
        let values = ts
            .iter()
            .map(|&t| {
                let k = solar::solar_day(t, lon) - DAY0;
                let truth = t - late(k);
                let mu0 = solar::position(truth, LAT, lon).cos_zenith;
                let (height, side, depth) = weather[(k + 1).clamp(0, days as i64 + 1) as usize];
                let morning = truth < solar::solar_noon(truth, lon);
                let dimmed = mu0 < depth && ((side < 0.0 && morning) || (side > 0.0 && !morning));
                5.0 * height * solar::haurwitz_ghi(mu0) / 1000.0 * if dimmed { 0.02 } else { 1.0 }
            })
            .collect();
        let mut meta = SeriesMeta::new("pv");
        meta.unit = Some("kW".into());
        (meta.latitude, meta.longitude) = (Some(LAT), Some(lon));
        SeriesFrame::with_default_quality(meta, ts, values).unwrap()
    }

    /// One hour late from day 100 to day 300 (not included) of the year.
    fn summer(k: i64) -> i64 {
        if (100..300).contains(&k) {
            NS_PER_HOUR
        } else {
            0
        }
    }

    fn run_with(params: serde_json::Value, f: &SeriesFrame) -> CheckOutput {
        let check: TimeShift = serde_json::from_value(params).unwrap();
        check.run(f, &CheckContext::from_frame(f)).unwrap()
    }

    fn run(f: &SeriesFrame) -> CheckOutput {
        run_with(serde_json::json!({}), f)
    }

    fn offsets(out: &CheckOutput) -> Vec<f64> {
        out.metrics.iter().filter(|m| m.name == "solar_noon_offset_minutes").map(|m| m.value).collect()
    }

    #[test]
    fn an_unshifted_series_gives_none() {
        let f = plant(0.0, 365, |_| 0, None);
        let out = run(&f);
        assert!(out.findings.is_empty(), "{:?}", out.findings);
        assert!(out.skipped.is_empty());
        // Every day of the year is judged, and its curve is centred on solar noon.
        let offsets = offsets(&out);
        assert_eq!(offsets.len(), 365);
        assert!(offsets.iter().all(|x| x.abs() < 2.0), "{offsets:?}");
        assert_eq!(out.metrics[0].ts, T0);
    }

    #[test]
    fn timestamps_one_hour_late_from_day_100_to_day_300_give_one_critical_dst_finding() {
        let f = plant(0.0, 365, summer, None);
        let out = run(&f);
        assert_eq!(out.findings.len(), 1, "{:?}", out.findings);
        let x = &out.findings[0];
        assert_eq!((x.check_id.as_str(), x.series_id.as_str()), (ID, "pv"));
        assert_eq!((x.dimension, x.severity), (Dimension::Integrity, Severity::Critical));
        let (from, to) = (T0 + 100 * NS_PER_DAY, T0 + 300 * NS_PER_DAY);
        assert_eq!((x.window.start, x.window.end), (from, to));
        let offset = x.evidence["offset_minutes"].as_f64().unwrap();
        assert!((offset - 60.0).abs() < 2.0, "{offset}");
        assert_eq!(
            x.evidence,
            serde_json::json!({
                "offset_minutes": offset, "days": 200, "from": from, "to": to, "pattern": "dst",
                "shift_min_minutes": 30.0, "latitude": LAT, "longitude": 0.0,
                "days_judged": 200, "days_left_out": 0,
            })
        );
        assert_eq!(
            x.summary,
            "The daily curve is 1 hour late against the sun from 2023-04-11 to 2023-10-28 (200 days): one \
             hour for the length of a summer or a winter, as timestamps that follow a clock with \
             daylight-saving time give it"
        );
        assert!((x.score_impact - 200.0 / 365.0).abs() < 0.01);
        // The metric shows the step.
        let offsets = offsets(&out);
        assert!(offsets[99].abs() < 2.0 && (offsets[100] - 60.0).abs() < 2.0, "{:?}", &offsets[98..102]);
        // An hour early is the same pattern.
        let out = run(&plant(0.0, 365, |k| -summer(k), None));
        assert_eq!(out.findings.len(), 1, "{:?}", out.findings);
        assert_eq!(out.findings[0].evidence["pattern"], "dst");
        assert!(out.findings[0].summary.contains("1 hour early"));
    }

    #[test]
    fn a_whole_series_two_hours_off_gives_time_zone() {
        let f = plant(0.0, 120, |_| 2 * NS_PER_HOUR, None);
        let out = run(&f);
        assert_eq!(out.findings.len(), 1, "{:?}", out.findings);
        let x = &out.findings[0];
        assert_eq!(x.evidence["pattern"], "time_zone");
        assert!((x.evidence["offset_minutes"].as_f64().unwrap() - 120.0).abs() < 2.0);
        assert_eq!((x.window.start, x.window.end), (T0, T0 + 120 * NS_PER_DAY));
        assert_eq!(x.evidence["days"], 120);
        assert!(
            x.summary.starts_with("The daily curve is 2 hours late against the sun from 2023-01-01 to")
                && x.summary.ends_with("(120 days): as a wrong time zone gives it"),
            "{}",
            x.summary
        );
        // A whole year one hour off is a time zone, not daylight saving: nothing is unshifted.
        let out = run(&plant(0.0, 200, |_| -NS_PER_HOUR, None));
        assert_eq!(out.findings[0].evidence["pattern"], "time_zone");
        // Fifty minutes are a time zone as well; forty are too little for one.
        let out = run(&plant(0.0, 60, |_| 50 * NS_PER_MIN, None));
        assert_eq!(out.findings[0].evidence["pattern"], "time_zone");
        let out = run(&plant(0.0, 60, |_| 40 * NS_PER_MIN, None));
        assert_eq!(out.findings[0].evidence["pattern"], "other");
        assert!(out.findings[0].summary.ends_with("too little for a time zone or a daylight-saving period"));
        // Twenty minutes are below the smallest shift that is reported, unless it is lowered.
        let f = plant(0.0, 60, |_| 20 * NS_PER_MIN, None);
        assert!(run(&f).findings.is_empty());
        let out = run_with(serde_json::json!({"shift_min": "5m"}), &f);
        assert_eq!(out.findings.len(), 1);
        assert_eq!(out.findings[0].evidence["pattern"], "other");
        assert_eq!(out.findings[0].evidence["shift_min_minutes"], 5.0);
    }

    #[test]
    fn cloudy_days_do_not_split_the_stretch() {
        let f = plant(0.0, 365, summer, Some(7));
        let out = run(&f);
        assert_eq!(out.findings.len(), 1, "{:?}", out.findings);
        let e = &out.findings[0].evidence;
        assert_eq!(e["pattern"], "dst");
        assert!((e["offset_minutes"].as_f64().unwrap() - 60.0).abs() < 3.0, "{e}");
        // The stretch is found to within three days: a cloudy day at its end is left out, and
        // a cloudy morning just before it moves a day's curve as the shift does.
        let day = |key: &str| (e[key].as_i64().unwrap() - T0) / NS_PER_DAY;
        assert!((97..=103).contains(&day("from")) && (297..=303).contains(&day("to")), "{e}");
        // ...and the cloudy days inside it are counted as left out, not as part of a second one.
        let (judged, left_out) = (e["days_judged"].as_i64().unwrap(), e["days_left_out"].as_i64().unwrap());
        assert!(left_out >= 30 && judged + left_out == e["days"].as_i64().unwrap(), "{e}");
        // The clouds do move single days by much more than the smallest shift.
        let offsets = offsets(&out);
        assert!(offsets[..100].iter().filter(|x| x.abs() > 15.0).count() >= 15);
        // Without a shift the same weather gives nothing.
        assert!(run(&plant(0.0, 365, |_| 0, Some(7))).findings.is_empty());
    }

    #[test]
    fn sites_at_150_east_and_120_west_give_the_same_results_as_one_at_0() {
        let result = |lon: f64| {
            let out = run(&plant(lon, 365, summer, None));
            assert_eq!(out.findings.len(), 1, "{lon}: {:?}", out.findings);
            let e = out.findings[0].evidence.clone();
            // The stretch in the site's solar days, counted from `DAY0`.
            let day = |key: &str| solar::solar_day(e[key].as_i64().unwrap(), lon) - DAY0;
            assert_eq!(e["from"], solar::solar_day_start(DAY0 + 100, lon));
            (
                day("from"),
                day("to"),
                e["days"].clone(),
                e["pattern"].clone(),
                e["offset_minutes"].as_f64().unwrap(),
                e["days_judged"].clone(),
            )
        };
        let greenwich = result(0.0);
        assert_eq!((greenwich.0, greenwich.1), (100, 300));
        for lon in [150.0, -120.0] {
            let site = result(lon);
            assert_eq!(
                (site.0, site.1, &site.2, &site.3, &site.5),
                (100, 300, &200.into(), &"dst".into(), &200.into())
            );
            assert!((site.4 - greenwich.4).abs() < 1.0, "{lon}: {} vs {}", site.4, greenwich.4);
        }
        // In UTC days the curve of a site at 150°E is cut at 14:00 local time: no UTC day
        // would hold a whole one. Its unshifted series is judged all the same.
        let out = run(&plant(150.0, 60, |_| 0, None));
        assert!(out.findings.is_empty());
        assert!(offsets(&out).len() >= 58);
    }

    #[test]
    fn a_series_without_location_or_of_another_unit_is_skipped_with_its_reason() {
        let f = plant(0.0, 40, |_| 2 * NS_PER_HOUR, None);
        let ctx = CheckContext::from_frame(&f);
        assert_eq!(run(&f).findings.len(), 1);
        let mut other = f.clone();
        for unit in [Some("degC"), Some("kWh"), None] {
            other.meta.unit = unit.map(str::to_string);
            let out = TimeShift::default().run(&other, &ctx).unwrap();
            assert_eq!(out.skipped, vec![(ID.to_string(), NOT_PV.to_string())], "{unit:?}");
            assert!(out.findings.is_empty() && out.metrics.is_empty());
        }
        for unit in ["W", "kw", "MW", "GW", "W/m2", "W/m²", "W m-2"] {
            other.meta.unit = Some(unit.into());
            assert_eq!(run(&other).findings.len(), 1, "{unit}");
        }
        let mut nowhere = f.clone();
        (nowhere.meta.latitude, nowhere.meta.longitude) = (None, None);
        let err = TimeShift::default().run(&nowhere, &ctx).unwrap_err();
        assert!(matches!(err, Error::MissingMetadata { ref check, field: "latitude" } if check == ID));
        let configs =
            vec![crate::CheckConfig { id: ID.into(), params: serde_json::Value::Null, enabled: true }];
        let out = crate::Registry::run(&configs, &nowhere, &ctx).unwrap();
        assert_eq!(out.skipped, vec![(ID.to_string(), "latitude".to_string())]);
    }

    #[test]
    fn days_that_cannot_be_judged_give_no_output() {
        // Fewer than twice `min_days` judged days.
        let f = plant(0.0, 9, |_| 2 * NS_PER_HOUR, None);
        assert_eq!(run(&f), CheckOutput::default());
        assert_eq!(run(&plant(0.0, 10, |_| 2 * NS_PER_HOUR, None)).findings.len(), 1);
        // Hourly samples are too coarse to place a day's edges.
        let f = plant(0.0, 40, |_| 2 * NS_PER_HOUR, None);
        let hourly = |f: &SeriesFrame| {
            let pick = |v: &[f64]| v.iter().step_by(4).copied().collect::<Vec<_>>();
            let ts = f.ts.iter().step_by(4).copied().collect();
            SeriesFrame::with_default_quality(f.meta.clone(), ts, pick(&f.values)).unwrap()
        };
        assert_eq!(run(&hourly(&f)), CheckOutput::default());
        // A series that is always 0, or always the same, has no day to judge.
        let mut flat = f.clone();
        flat.values.fill(0.0);
        assert_eq!(run(&flat), CheckOutput::default());
        flat.values.fill(3.0);
        assert_eq!(run(&flat), CheckOutput::default());
        // A day with a hole in its daylight is not judged; the others are.
        let mut holed = f.clone();
        for v in &mut holed.values[20 * 96 + 44..20 * 96 + 60] {
            *v = f64::NAN;
        }
        let (whole, out) = (run(&f), run(&holed));
        assert_eq!(offsets(&out).len(), offsets(&whole).len() - 1);
        assert_eq!(out.findings.len(), 1);
        assert_eq!(out.findings[0].evidence["days"], whole.findings[0].evidence["days"]);
        // Samples out of order, and repeated, change nothing.
        let mut shuffled = f.clone();
        shuffled.ts.reverse();
        shuffled.values.reverse();
        shuffled.ts.push(f.ts[2000]);
        shuffled.values.push(f.values[2000]);
        shuffled.quality.push(f.quality[0]);
        assert_eq!(run(&shuffled), whole);
        let empty = SeriesFrame::with_default_quality(f.meta.clone(), vec![], vec![]).unwrap();
        assert_eq!(run(&empty), CheckOutput::default());
    }

    #[test]
    fn a_short_stretch_needs_min_days_and_a_majority_of_its_fortnight() {
        let late = |days: i64| move |k: i64| if (30..30 + days).contains(&k) { NS_PER_HOUR } else { 0 };
        // Nine days an hour late are found: an hour for nine days is no daylight-saving
        // period, so it reads as a time-zone step.
        let out = run(&plant(0.0, 60, late(9), None));
        assert_eq!(out.findings.len(), 1, "{:?}", out.findings);
        let e = &out.findings[0].evidence;
        assert_eq!((&e["days"], &e["from"]), (&9.into(), &(T0 + 30 * NS_PER_DAY).into()));
        assert_eq!(e["pattern"], "time_zone");
        // Six days are outliers among the fifteen days around each of them, and left out
        // like cloudy days are.
        assert!(run(&plant(0.0, 60, late(6), None)).findings.is_empty());
        // With the outlier rule out of the way `min_days` decides: six days are a stretch;
        // two are not (no stretch of five days has its median with them), unless the
        // shortest stretch is two days.
        let wide = |min_days: usize| serde_json::json!({"zscore_cutoff": 1e6, "min_days": min_days});
        assert_eq!(run_with(wide(5), &plant(0.0, 60, late(6), None)).findings.len(), 1);
        assert!(run_with(wide(5), &plant(0.0, 60, late(2), None)).findings.is_empty());
        let out = run_with(wide(2), &plant(0.0, 60, late(2), None));
        assert_eq!(out.findings.len(), 1, "{:?}", out.findings);
        assert_eq!(out.findings[0].evidence["days"], 2);
    }

    #[test]
    fn patterns_follow_size_length_and_neighbours() {
        let s = |offset: f64, days: i64| Segment { first_day: 0, last_day: days - 1, offset, judged: 1 };
        assert_eq!(pattern(&s(58.0, 200), true), "dst");
        assert_eq!(pattern(&s(-70.0, 120), true), "dst");
        assert_eq!(pattern(&s(58.0, 200), false), "time_zone");
        assert_eq!(pattern(&s(58.0, 119), true), "time_zone");
        assert_eq!(pattern(&s(58.0, 251), true), "time_zone");
        assert_eq!(pattern(&s(76.0, 200), true), "time_zone");
        assert_eq!(pattern(&s(-330.0, 30), false), "time_zone");
        assert_eq!(pattern(&s(-439.0, 30), false), "time_zone");
        assert_eq!(pattern(&s(45.0, 30), false), "time_zone");
        assert_eq!(pattern(&s(44.0, 30), true), "other");
        assert_eq!(pattern(&s(-41.0, 30), false), "other");
        assert_eq!(pattern(&s(9.0, 30), false), "other");
        assert_eq!(
            [words(60.0), words(-125.0), words(45.4), words(1.0), words(61.0)],
            ["1 hour", "2 hours 5 minutes", "45 minutes", "1 minute", "1 hour 1 minute"]
        );
    }

    #[test]
    fn the_affected_fraction_is_the_part_of_the_stretch_inside_the_window() {
        // The stretch covers days 100 to 300; a run over days 250 to 350 holds 50 of its days.
        let f = plant(0.0, 365, summer, None);
        let window = Window::new(T0 + 250 * NS_PER_DAY, T0 + 350 * NS_PER_DAY);
        let ctx = CheckContext { now_ns: window.end, window, profile: None, shut_in: None };
        let out = TimeShift::default().run(&f, &ctx).unwrap();
        assert_eq!(out.findings.len(), 1, "{:?}", out.findings);
        let x = &out.findings[0];
        assert_eq!((x.window.start, x.window.end), (T0 + 100 * NS_PER_DAY, T0 + 300 * NS_PER_DAY));
        assert!((x.score_impact - 0.5).abs() < 1e-9, "{}", x.score_impact);
        // A window after the stretch holds none of it.
        let window = Window::new(T0 + 320 * NS_PER_DAY, T0 + 360 * NS_PER_DAY);
        let out = TimeShift::default()
            .run(&f, &CheckContext { now_ns: window.end, window, profile: None, shut_in: None });
        assert_eq!(out.unwrap().findings[0].score_impact, 0.0);
    }

    #[test]
    fn a_huge_min_days_gives_no_output_and_no_overflow() {
        let f = plant(0.0, 12, |_| 2 * NS_PER_HOUR, None);
        for min_days in [usize::MAX, usize::MAX / 2 + 1, usize::MAX / 2, 1 << 40] {
            let out = run_with(serde_json::json!({"min_days": min_days}), &f);
            assert_eq!(out, CheckOutput::default(), "{min_days}");
        }
        // Six days is the most twelve judged days allow.
        assert_eq!(run_with(serde_json::json!({"min_days": 6}), &f).findings.len(), 1);
        assert_eq!(run_with(serde_json::json!({"min_days": 7}), &f), CheckOutput::default());
    }

    #[test]
    fn bad_params_are_invalid() {
        let f = plant(0.0, 12, |_| 0, None);
        let ctx = CheckContext::from_frame(&f);
        for (params, message) in [
            (serde_json::json!({"shift_min": "soon"}), "cannot parse duration"),
            (serde_json::json!({"shift_min": "0m"}), "shift_min must be"),
            (serde_json::json!({"zscore_cutoff": 0}), "zscore_cutoff must be"),
            (serde_json::json!({"threshold": 0}), "threshold must be"),
            (serde_json::json!({"threshold": 1}), "threshold must be"),
            (serde_json::json!({"min_days": 0}), "min_days must be"),
            (serde_json::json!({"penalty": -1}), "penalty must be"),
        ] {
            let check: TimeShift = serde_json::from_value(params).unwrap();
            let err = check.run(&f, &ctx).unwrap_err();
            assert!(matches!(err, Error::InvalidParams { .. }) && err.to_string().contains(message), "{err}");
        }
        for params in [serde_json::json!({"min_days": -1}), serde_json::json!({"severity": "huge"})] {
            assert!(matches!(crate::Registry::build(ID, &params), Err(Error::InvalidParams { .. })));
        }
    }
}
