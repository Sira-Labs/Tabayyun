//! `energy.pv.clipping` — the level at which a PV plant's power is cut off by its inverters,
//! the share of each day that is clipped, and clipping the data does not flag (catalogue #29,
//! spec 044, ADR-0023).
//!
//! For a power series whose metadata carries the plant's AC capacity (`ac_capacity`, in the
//! series' unit).
//!
//! 1. Days are solar days of the site when the series has a location, else UTC days. The
//!    daily curve has one value per position of the day's grid (the series' expected interval,
//!    which must be at most 30 minutes; positions are at least five minutes wide, so that the
//!    slope between two of them is not a single sample's noise): the `power_quantile` of the
//!    samples at that position over all days, as a share of the capacity.
//! 2. A flat top is the longest run of neighbouring positions whose curve is above
//!    `power_min` and between which its slope is below `slope_max` per minute; every position
//!    of the run counts for its length and its mean (two neighbouring positions of 30 minutes
//!    are an hour). One of at least `min_flat` means the plant clips; its mean is the level.
//! 3. A sample at or above the level minus `margin` is clipped. `clipped_share` of a day is
//!    its clipped samples over its samples above 1 % of the capacity.
//! 4. A day has unflagged clipping when clipped samples of quality `good` follow each other
//!    for at least `min_duration`; a sample marked `uncertain` or `estimated` counts as
//!    flagged by its source (ADR-0023) and ends such a run, as a sample below the level does.
//!    Days with unflagged clipping that follow each other give one finding.
//!
//! Samples of quality `bad` and without a value are left out everywhere; `uncertain` ones
//! count for the curve and the metric.

use super::{duration_param, expected_interval, metric, Check, CheckContext, CheckOutput};
use crate::cross::num;
use crate::error::{Error, Result};
use crate::finding::{Dimension, Finding, Severity, Window};
use crate::frame::SeriesFrame;
use crate::profile::quantile_f64;
use crate::quality::Quality;
use crate::solar;
use crate::time::{format_duration, format_utc, NS_PER_MIN};
use serde::{Deserialize, Serialize};

pub const ID: &str = "energy.pv.clipping";
/// Why the check did not run on a series whose unit is not one of power.
pub const NOT_POWER: &str = "not a power series";
const POWER_UNITS: &[&str] = &["w", "kw", "mw", "gw"];
/// Coarsest cadence at which a day's curve can be drawn.
const MAX_INTERVAL: i64 = 30 * NS_PER_MIN;
/// Narrowest position of the daily curve: finer series share a position.
const MIN_POSITION: i64 = 5 * NS_PER_MIN;
/// A sample counts for a day's `clipped_share` when it is above this share of the capacity.
const DAYLIGHT_SHARE: f64 = 0.01;

/// Whether `unit` is a unit of power (`W`, `kW`, `MW`, `GW`, any case).
pub(crate) fn is_power_unit(unit: Option<&str>) -> bool {
    unit.is_some_and(|u| POWER_UNITS.contains(&u.trim().to_ascii_lowercase().as_str()))
}

#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(default)]
pub struct PvClipping {
    /// Largest slope of the daily curve inside a flat top, per minute, as a share of capacity.
    pub slope_max: f64,
    /// A flat top lies above this share of capacity.
    pub power_min: f64,
    /// Quantile over days that makes the daily curve.
    pub power_quantile: f64,
    /// Shortest flat top of the daily curve.
    pub min_flat: String,
    /// A sample is clipped at or above the level minus this share of it.
    pub margin: f64,
    /// Shortest unflagged clipping of a day that is reported; empty: one sample.
    pub min_duration: String,
    /// Days with data needed for the daily curve.
    pub min_days: usize,
    pub severity: Severity,
}

impl Default for PvClipping {
    fn default() -> Self {
        Self {
            slope_max: 0.0001,
            power_min: 0.75,
            power_quantile: 0.995,
            min_flat: "1h".into(),
            margin: 0.01,
            min_duration: "30m".into(),
            min_days: 10,
            severity: Severity::Low,
        }
    }
}

/// One day with data, as the second pass over the samples sees it.
#[derive(Debug, Clone, Copy, Default)]
struct Day {
    day: i64,
    /// Samples above 1 % of the capacity.
    daylight: usize,
    clipped: usize,
    /// Clipped samples of quality `good`.
    unflagged: usize,
    /// Longest run of them, in ns; 0 when none is at least `min_duration` long.
    longest: i64,
}

/// The longest flat run of `curve` (position, power in the series' unit): neighbouring
/// positions that are both above `power_min` of `capacity` and between which the curve's
/// slope is below `slope_max` of the capacity per minute. Returns the first and last index
/// of the run's positions, both included (a run of one flat step is two positions); the
/// first of equals.
fn flat_top(
    curve: &[(i64, f64)],
    capacity: f64,
    minutes: f64,
    power_min: f64,
    slope_max: f64,
) -> Option<(usize, usize)> {
    let high = |p: &(i64, f64)| p.1 / capacity > power_min;
    // Whether the step from position `i` to the next one is flat.
    let flat = |i: usize| {
        let (Some(here), Some(next)) = (curve.get(i), curve.get(i + 1)) else {
            return false;
        };
        high(here)
            && high(next)
            && i128::from(next.0) - i128::from(here.0) == 1
            && (next.1 - here.1).abs() / capacity / minutes < slope_max
    };
    // Steps `s..e` join the positions `s..=e`.
    super::runs_where(curve.len(), flat).into_iter().fold(None, |best: Option<(usize, usize)>, (s, e)| {
        match best {
            Some((first, last)) if last - first >= e - s => best,
            _ => Some((s, e)),
        }
    })
}

impl PvClipping {
    /// `(min_flat, min_duration)` in ns. Needs no series: the registry calls it when the
    /// check is built, so that a configuration the check would refuse is not saved.
    pub(crate) fn validate(&self) -> Result<(i64, i64)> {
        let invalid = |reason: &str| Error::InvalidParams { check: ID.into(), reason: reason.into() };
        if !(self.slope_max.is_finite() && self.slope_max > 0.0) {
            return Err(invalid("slope_max must be a number above 0"));
        }
        if !(self.power_min.is_finite() && self.power_min > 0.0) {
            return Err(invalid("power_min must be a number above 0"));
        }
        if !(self.power_quantile > 0.0 && self.power_quantile <= 1.0) {
            return Err(invalid("power_quantile must be above 0 and at most 1"));
        }
        if !(self.margin >= 0.0 && self.margin < 1.0) {
            return Err(invalid("margin must be 0 or more and below 1"));
        }
        if self.min_days == 0 {
            return Err(invalid("min_days must be at least 1"));
        }
        let min_flat = duration_param(ID, "min_flat", &self.min_flat)?;
        if min_flat <= 0 {
            return Err(invalid("min_flat must be above 0"));
        }
        if self.min_duration.trim().is_empty() {
            return Ok((min_flat, 0));
        }
        Ok((min_flat, duration_param(ID, "min_duration", &self.min_duration)?.max(0)))
    }
}

impl Check for PvClipping {
    fn id(&self) -> &'static str {
        ID
    }
    fn dimension(&self) -> Dimension {
        Dimension::Plausibility
    }
    fn default_severity(&self) -> Severity {
        self.severity
    }

    fn run(&self, frame: &SeriesFrame, ctx: &CheckContext) -> Result<CheckOutput> {
        let (min_flat, min_duration) = self.validate()?;
        let mut out = CheckOutput::default();
        if !is_power_unit(frame.meta.unit.as_deref()) {
            out.skipped.push((ID.into(), NOT_POWER.into()));
            return Ok(out);
        }
        let Some(capacity) = frame.meta.capacity() else {
            return Err(Error::MissingMetadata { check: ID.into(), field: "ac_capacity" });
        };
        let (f, _) = frame.normalized();
        let Some(interval) = expected_interval(&f, ctx).filter(|i| (1..=MAX_INTERVAL).contains(i)) else {
            return Ok(out);
        };
        // Without a location the days are UTC days: solar days at longitude 0.
        let lon = f.meta.location().map_or(0.0, |(_, lon)| lon);
        let width = interval.max(MIN_POSITION);
        let counts = |i: usize| f.values[i].is_finite() && f.quality[i] != Quality::Bad;

        // First pass: the days with data, and every sample at its position of the day.
        let mut days: Vec<(i64, usize, usize)> = Vec::new(); // (day, from, to)
        let mut points: Vec<(i64, f64)> = Vec::new(); // (position, value)
        let mut s = 0;
        while s < f.len() {
            let day = solar::solar_day(f.ts[s], lon);
            let mut e = s + 1;
            while e < f.len() && solar::solar_day(f.ts[e], lon) == day {
                e += 1;
            }
            let start = i128::from(solar::solar_day_start(day, lon));
            let before = points.len();
            points.extend((s..e).filter(|&i| counts(i)).map(|i| {
                let position = (i128::from(f.ts[i]) - start).div_euclid(i128::from(width));
                (position as i64, f.values[i])
            }));
            if points.len() > before {
                days.push((day, s, e));
            }
            s = e;
        }
        if days.len() < self.min_days {
            return Ok(out);
        }
        points.sort_by(|a, b| a.0.cmp(&b.0).then(a.1.total_cmp(&b.1)));
        let curve: Vec<(i64, f64)> = points
            .chunk_by(|a, b| a.0 == b.0)
            .map(|at| {
                let values: Vec<f64> = at.iter().map(|p| p.1).collect();
                (at[0].0, quantile_f64(&values, self.power_quantile))
            })
            .collect();
        drop(points);

        let minutes = width as f64 / NS_PER_MIN as f64;
        let top = flat_top(&curve, capacity, minutes, self.power_min, self.slope_max)
            .filter(|(first, last)| ((last - first + 1) as i128) * i128::from(width) >= i128::from(min_flat));
        let Some((first, last)) = top else {
            // The plant does not clip.
            for &(day, ..) in &days {
                out.metrics.push(metric(ID, &f, "clipped_share", solar::solar_day_start(day, lon), 0.0));
            }
            return Ok(out);
        };
        // The level is the mean of the curve over the flat top, in the series' unit and never
        // outside the values it is the mean of: a plateau of one value is that value exactly,
        // so that with a margin of 0 the samples at the plateau are at the level.
        let top_values = curve[first..=last].iter().map(|p| p.1);
        let (lowest, highest) =
            top_values.clone().fold((f64::MAX, f64::MIN), |(lo, hi), v| (lo.min(v), hi.max(v)));
        let level = (top_values.sum::<f64>() / (last - first + 1) as f64).clamp(lowest, highest);
        let level_share = level / capacity;
        let threshold = if self.margin > 0.0 { level * (1.0 - self.margin) } else { level };
        let (top_from, top_to) = (curve[first].0 as f64 * minutes, (curve[last].0 as f64 + 1.0) * minutes);
        // Two samples follow each other when no more than one and a half intervals apart.
        let follows = |a: i64, b: i64| b.abs_diff(a) <= (interval as u64) + (interval as u64) / 2;

        // Second pass: each day's clipped samples and its runs of unflagged ones.
        let mut judged: Vec<Day> = Vec::with_capacity(days.len());
        for &(day, from, to) in &days {
            let mut d = Day { day, ..Day::default() };
            let clipped = |i: usize| counts(i) && f.values[i] >= threshold;
            let unflagged = |i: usize| clipped(i) && f.quality[i] == Quality::Good;
            d.daylight = (from..to).filter(|&i| counts(i) && f.values[i] > DAYLIGHT_SHARE * capacity).count();
            d.clipped = (from..to).filter(|&i| clipped(i)).count();
            d.unflagged = (from..to).filter(|&i| unflagged(i)).count();
            let mut i = from;
            while i < to {
                if !unflagged(i) {
                    i += 1;
                    continue;
                }
                let run_start = i;
                while i + 1 < to && unflagged(i + 1) && follows(f.ts[i], f.ts[i + 1]) {
                    i += 1;
                }
                let run = Window::new(f.ts[run_start], f.ts[i].saturating_add(interval)).duration();
                if run >= min_duration {
                    d.longest = d.longest.max(run);
                }
                i += 1;
            }
            let share = if d.daylight == 0 { 0.0 } else { (d.clipped as f64 / d.daylight as f64).min(1.0) };
            out.metrics.push(metric(ID, &f, "clipped_share", solar::solar_day_start(day, lon), share));
            judged.push(d);
        }
        out.metrics.push(metric(ID, &f, "clipping_level", ctx.window.end, level));

        // Days with unflagged clipping that follow each other are one finding.
        let unit = f.meta.unit.as_deref().map_or("", str::trim);
        let mut k = 0;
        while k < judged.len() {
            if judged[k].longest == 0 {
                k += 1;
                continue;
            }
            let from = k;
            while k + 1 < judged.len()
                && judged[k + 1].longest > 0
                && i128::from(judged[k + 1].day) - i128::from(judged[k].day) == 1
            {
                k += 1;
            }
            let stretch = &judged[from..=k];
            k += 1;
            let window = Window::new(
                solar::solar_day_start(stretch[0].day, lon),
                solar::solar_day_start(stretch[stretch.len() - 1].day.saturating_add(1), lon),
            );
            let longest = stretch.iter().map(|d| d.longest).max().unwrap_or(0);
            let summary = format!(
                "Power is cut off at {} {unit} ({} % of the AC capacity of {} {unit}) on {} from {} to {}, for \
                 up to {} a day, and the samples are not flagged: the inverters clip, the plant does not \
                 underperform",
                num(level),
                num(level_share * 100.0),
                num(capacity),
                if stretch.len() == 1 { "1 day".to_string() } else { format!("{} days", stretch.len()) },
                format_utc(window.start),
                format_utc(window.end),
                format_duration(longest),
            );
            out.findings.push(Finding::new(
                ID,
                &f.meta.id,
                Dimension::Plausibility,
                self.severity,
                window,
                ctx.window.overlap_fraction(&window),
                summary,
                serde_json::json!({
                    "level": level, "level_share": level_share, "ac_capacity": capacity,
                    "days": stretch.len(),
                    "clipped_samples": stretch.iter().map(|d| d.clipped).sum::<usize>(),
                    "unflagged_samples": stretch.iter().map(|d| d.unflagged).sum::<usize>(),
                    "longest_minutes": longest as f64 / NS_PER_MIN as f64,
                    "flat_top_from": top_from, "flat_top_to": top_to,
                    "from": window.start, "to": window.end,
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
    use crate::time::{NS_PER_DAY, NS_PER_SEC};

    const T0: i64 = 1_685_577_600 * NS_PER_SEC; // 2023-06-01T00:00Z
    const STEP: i64 = 15 * NS_PER_MIN;
    const LAT: f64 = 37.0;
    const DAYS: usize = 30;

    /// Whether solar day `k` (counted from the first) of the synthetic month is clear: five
    /// overcast days, twenty clear ones, five overcast ones.
    fn clear(k: i64) -> bool {
        (5..25).contains(&k)
    }

    /// `DAYS` days of quarter-hourly power (kW) of a plant of 100 kW AC at longitude `lon`:
    /// 100 kW at noon under a clear sky, a fifth of it on overcast days, cut off at `cut` kW.
    fn plant(lon: f64, cut: f64) -> SeriesFrame {
        let first = solar::solar_day(T0, lon);
        let peak = solar::haurwitz_ghi(solar::position(solar::solar_noon(T0, lon), LAT, lon).cos_zenith);
        let ts: Vec<i64> = (0..(DAYS * 96) as i64).map(|i| T0 + i * STEP).collect();
        let values = ts
            .iter()
            .map(|&t| {
                let sky = if clear(solar::solar_day(t, lon) - first) { 1.0 } else { 0.2 };
                let dc = 100.0 * sky * solar::haurwitz_ghi(solar::position(t, LAT, lon).cos_zenith) / peak;
                dc.min(cut)
            })
            .collect();
        let mut meta = SeriesMeta::new("pv");
        meta.unit = Some("kW".into());
        meta.ac_capacity = Some(100.0);
        (meta.latitude, meta.longitude) = (Some(LAT), Some(lon));
        SeriesFrame::with_default_quality(meta, ts, values).unwrap()
    }

    fn run_with(params: serde_json::Value, f: &SeriesFrame) -> CheckOutput {
        let check: PvClipping = serde_json::from_value(params).unwrap();
        check.run(f, &CheckContext::from_frame(f)).unwrap()
    }

    fn run(f: &SeriesFrame) -> CheckOutput {
        run_with(serde_json::json!({}), f)
    }

    fn shares(out: &CheckOutput) -> Vec<f64> {
        out.metrics.iter().filter(|m| m.name == "clipped_share").map(|m| m.value).collect()
    }

    fn level(out: &CheckOutput) -> Option<f64> {
        out.metrics.iter().find(|m| m.name == "clipping_level").map(|m| m.value)
    }

    #[test]
    fn a_plant_of_100_kw_cut_at_80_kw_gives_the_level_and_one_finding_over_the_clear_stretch() {
        let f = plant(0.0, 80.0);
        let out = run(&f);
        assert!(out.skipped.is_empty());
        let found = level(&out).unwrap();
        assert!((found - 80.0).abs() < 0.8, "{found}");
        // The level is written once, at the end of the window.
        let levels: Vec<i64> =
            out.metrics.iter().filter(|m| m.name == "clipping_level").map(|m| m.ts).collect();
        assert_eq!(levels, vec![CheckContext::from_frame(&f).window.end]);
        // One share per day, at the day's start: above 0 on clear days, 0 on overcast ones.
        let shares = shares(&out);
        assert_eq!(shares.len(), DAYS);
        for (k, share) in shares.iter().enumerate() {
            assert_eq!(*share > 0.0, clear(k as i64), "day {k}: {share}");
            assert!(*share < 0.6, "day {k}: {share}");
        }
        assert!(shares[10] > 0.3, "{shares:?}");
        let days: Vec<i64> = out.metrics.iter().filter(|m| m.name == "clipped_share").map(|m| m.ts).collect();
        assert_eq!(days, (0..DAYS as i64).map(|k| T0 + k * NS_PER_DAY).collect::<Vec<_>>());
        // One finding over the twenty clear days.
        assert_eq!(out.findings.len(), 1, "{:?}", out.findings);
        let x = &out.findings[0];
        assert_eq!((x.check_id.as_str(), x.series_id.as_str()), (ID, "pv"));
        assert_eq!((x.dimension, x.severity), (Dimension::Plausibility, Severity::Low));
        let (from, to) = (T0 + 5 * NS_PER_DAY, T0 + 25 * NS_PER_DAY);
        assert_eq!((x.window.start, x.window.end), (from, to));
        let e = &x.evidence;
        let clipped = e["clipped_samples"].as_u64().unwrap();
        let longest = e["longest_minutes"].as_f64().unwrap();
        let (top_from, top_to) = (e["flat_top_from"].as_f64().unwrap(), e["flat_top_to"].as_f64().unwrap());
        // About five and a half hours a day around noon.
        assert!((20 * 18..=20 * 26).contains(&clipped), "{clipped}");
        assert!((270.0..=390.0).contains(&longest), "{longest}");
        assert!(top_from > 480.0 && top_from < 720.0 && top_to > 720.0 && top_to < 960.0, "{e}");
        assert_eq!(
            *e,
            serde_json::json!({
                "level": found, "level_share": found / 100.0, "ac_capacity": 100.0, "days": 20,
                "clipped_samples": clipped, "unflagged_samples": clipped, "longest_minutes": longest,
                "flat_top_from": top_from, "flat_top_to": top_to, "from": from, "to": to,
            })
        );
        assert_eq!(
            x.summary,
            format!(
                "Power is cut off at 80 kW (80 % of the AC capacity of 100 kW) on 20 days from 2023-06-06 \
                 to 2023-06-26, for up to {} a day, and the samples are not flagged: the inverters clip, \
                 the plant does not underperform",
                format_duration(longest as i64 * NS_PER_MIN)
            )
        );
        assert!((x.score_impact - 0.1 * 20.0 / 30.0).abs() < 0.001, "{}", x.score_impact);
    }

    #[test]
    fn the_same_plant_without_clipping_gives_no_finding_and_shares_of_0() {
        let f = plant(0.0, f64::INFINITY);
        // It does reach its capacity at noon.
        let max = f.values.iter().copied().fold(0.0, f64::max);
        assert!((99.0..=102.0).contains(&max), "{max}");
        let out = run(&f);
        assert!(out.findings.is_empty(), "{:?}", out.findings);
        assert_eq!(shares(&out), vec![0.0; DAYS]);
        assert_eq!(level(&out), None);
        assert!(out.skipped.is_empty());
        // A plant that clips below `power_min` of its capacity is not judged as clipping either.
        let out = run(&plant(0.0, 70.0));
        assert!(out.findings.is_empty() && level(&out).is_none());
        assert_eq!(run_with(serde_json::json!({"power_min": 0.6}), &plant(0.0, 70.0)).findings.len(), 1);
        // The round top of a clear day is flat, too, by a wider measure: with the slope and the
        // shortest flat top of the catalogue (0.35 % a minute, half an hour) the plant that
        // does not clip would be given a level at its maximum, and a finding on every clear day.
        let catalogue = serde_json::json!({"slope_max": 0.0035, "min_flat": "30m"});
        let out = run_with(catalogue, &plant(0.0, f64::INFINITY));
        assert!(level(&out).is_some_and(|l| l > 90.0) && !out.findings.is_empty());
    }

    #[test]
    fn clipped_samples_marked_uncertain_count_in_the_metric_and_give_no_finding() {
        let clean = plant(0.0, 80.0);
        let expected = run(&clean);
        for quality in [Quality::Uncertain, Quality::Estimated] {
            let mut f = clean.clone();
            for i in 0..f.len() {
                if f.values[i] >= 79.0 {
                    f.quality[i] = quality;
                }
            }
            let out = run(&f);
            assert!(out.findings.is_empty(), "{quality:?}: {:?}", out.findings);
            assert_eq!(shares(&out), shares(&expected), "{quality:?}");
            assert_eq!(level(&out), level(&expected));
        }
        // Flagged on some days only: the finding is cut at them.
        let mut f = clean.clone();
        for i in 0..f.len() {
            let k = (f.ts[i] - T0) / NS_PER_DAY;
            if f.values[i] >= 79.0 && (10..12).contains(&k) {
                f.quality[i] = Quality::Uncertain;
            }
        }
        let out = run(&f);
        let spans: Vec<(i64, i64)> = out
            .findings
            .iter()
            .map(|x| ((x.window.start - T0) / NS_PER_DAY, (x.window.end - T0) / NS_PER_DAY))
            .collect();
        assert_eq!(spans, vec![(5, 10), (12, 25)]);
        assert_eq!(out.findings[0].evidence["days"], 5);
        // Samples of bad quality are no samples: not clipped, and not in the share.
        let mut f = clean.clone();
        for i in 0..f.len() {
            if f.values[i] >= 79.0 {
                f.quality[i] = Quality::Bad;
            }
        }
        let out = run(&f);
        assert!(out.findings.is_empty() && level(&out).is_none());
        assert_eq!(shares(&out), vec![0.0; DAYS]);
    }

    #[test]
    fn a_flagged_sample_ends_a_run_and_short_runs_are_not_reported() {
        // One sample of each clear day's top marked estimated, at noon: two runs of about
        // two and three quarter hours remain.
        let clean = plant(0.0, 80.0);
        let mut f = clean.clone();
        for k in 5..25 {
            f.quality[k * 96 + 48] = Quality::Estimated;
        }
        let out = run(&f);
        assert_eq!(out.findings.len(), 1);
        let (whole, halved) = (&run(&clean).findings[0].evidence, &out.findings[0].evidence);
        let longest = halved["longest_minutes"].as_f64().unwrap();
        assert!(longest < 0.6 * whole["longest_minutes"].as_f64().unwrap(), "{longest}");
        assert_eq!(halved["clipped_samples"], whole["clipped_samples"]);
        assert_eq!(
            halved["unflagged_samples"].as_u64().unwrap(),
            whole["unflagged_samples"].as_u64().unwrap() - 20
        );
        // Neither half is four hours long, and they are not joined.
        assert!(run_with(serde_json::json!({"min_duration": "4h"}), &f).findings.is_empty());
        assert_eq!(run_with(serde_json::json!({"min_duration": "4h"}), &clean).findings.len(), 1);
        // A missing sample ends a run as well.
        let mut holed = clean.clone();
        for k in 5..25 {
            holed.values[k * 96 + 48] = f64::NAN;
        }
        assert!(run_with(serde_json::json!({"min_duration": "4h"}), &holed).findings.is_empty());
        // With an empty minimum one clipped sample of a day is enough.
        let mut single = clean.clone();
        for i in 0..single.len() {
            if single.values[i] >= 79.0 && i % 96 != 48 {
                single.quality[i] = Quality::Estimated;
            }
        }
        assert!(run(&single).findings.is_empty());
        let out = run_with(serde_json::json!({"min_duration": ""}), &single);
        assert_eq!(out.findings.len(), 1);
        assert_eq!(out.findings[0].evidence["longest_minutes"], 15.0);
        assert_eq!(out.findings[0].evidence["unflagged_samples"], 20);
    }

    #[test]
    fn fewer_than_min_days_another_unit_or_no_capacity_give_no_output_or_the_skip() {
        let f = plant(0.0, 80.0);
        let ctx = CheckContext::from_frame(&f);
        // Nine days of data.
        let short = |days: usize| {
            let n = days * 96;
            let (from, to) = (5 * 96, 5 * 96 + n);
            SeriesFrame::with_default_quality(
                f.meta.clone(),
                f.ts[from..to].to_vec(),
                f.values[from..to].to_vec(),
            )
            .unwrap()
        };
        assert_eq!(run(&short(9)), CheckOutput::default());
        assert_eq!(run(&short(10)).findings.len(), 1);
        assert_eq!(run_with(serde_json::json!({"min_days": 31}), &f), CheckOutput::default());
        // A series in W/m², in kWh or without a unit is no power series.
        let mut other = f.clone();
        for unit in [Some("W/m2"), Some("kWh"), Some("degC"), None] {
            other.meta.unit = unit.map(str::to_string);
            let out = PvClipping::default().run(&other, &ctx).unwrap();
            assert_eq!(out.skipped, vec![(ID.to_string(), NOT_POWER.to_string())], "{unit:?}");
            assert!(out.findings.is_empty() && out.metrics.is_empty());
        }
        for unit in ["W", "kw", " MW ", "GW"] {
            other.meta.unit = Some(unit.into());
            assert_eq!(run(&other).findings.len(), 1, "{unit}");
        }
        // The unit comes before the capacity.
        other.meta.unit = Some("W/m2".into());
        other.meta.ac_capacity = None;
        assert_eq!(PvClipping::default().run(&other, &ctx).unwrap().skipped.len(), 1);
        // Without `ac_capacity` the check is skipped as missing metadata.
        let mut plain = f.clone();
        plain.meta.ac_capacity = None;
        let err = PvClipping::default().run(&plain, &ctx).unwrap_err();
        assert!(matches!(err, Error::MissingMetadata { ref check, field: "ac_capacity" } if check == ID));
        let configs =
            vec![crate::CheckConfig { id: ID.into(), params: serde_json::Value::Null, enabled: true }];
        let out = crate::Registry::run(&configs, &plain, &ctx).unwrap();
        assert_eq!(out.skipped, vec![(ID.to_string(), "ac_capacity".to_string())]);
        // Hourly samples are too coarse for a day's curve; an empty frame has none.
        let hourly = SeriesFrame::with_default_quality(
            f.meta.clone(),
            f.ts.iter().step_by(4).copied().collect(),
            f.values.iter().step_by(4).copied().collect(),
        )
        .unwrap();
        assert_eq!(run(&hourly), CheckOutput::default());
        let empty = SeriesFrame::with_default_quality(f.meta.clone(), vec![], vec![]).unwrap();
        assert_eq!(run(&empty), CheckOutput::default());
    }

    #[test]
    fn days_are_solar_days_with_a_location_and_utc_days_without() {
        // At 150°E the plant's noon is at 02:00 UTC: its solar days hold whole curves.
        let greenwich = run(&plant(0.0, 80.0));
        for lon in [150.0, -120.0] {
            let f = plant(lon, 80.0);
            let out = run(&f);
            assert_eq!(out.findings.len(), 1, "{lon}: {:?}", out.findings);
            let (e, g) = (&out.findings[0].evidence, &greenwich.findings[0].evidence);
            assert_eq!(e["days"], 20, "{lon}");
            assert!((e["level"].as_f64().unwrap() - 80.0).abs() < 0.8);
            // The flat top lies at the same minutes of the solar day.
            for key in ["flat_top_from", "flat_top_to"] {
                assert!((e[key].as_f64().unwrap() - g[key].as_f64().unwrap()).abs() <= 15.0, "{lon}: {e}");
            }
            let first = solar::solar_day(T0, lon);
            assert_eq!(e["from"], solar::solar_day_start(first + 5, lon));
            assert_eq!(e["to"], solar::solar_day_start(first + 25, lon));
        }
        // Without a location the days are UTC days, and the plant is judged all the same.
        let mut f = plant(0.0, 80.0);
        (f.meta.latitude, f.meta.longitude) = (None, None);
        assert_eq!(run(&f), greenwich);
        let mut f = plant(150.0, 80.0);
        (f.meta.latitude, f.meta.longitude) = (None, None);
        let out = run(&f);
        assert!((level(&out).unwrap() - 80.0).abs() < 0.8);
        assert!(!out.findings.is_empty());
        assert!(out.findings.iter().all(|x| (x.window.start - T0) % NS_PER_DAY == 0));
    }

    #[test]
    fn a_series_finer_than_five_minutes_shares_positions_and_keeps_its_runs() {
        // The same plant every minute: fifteen times the samples, the same level and days.
        let lon = 0.0;
        let peak = solar::haurwitz_ghi(solar::position(solar::solar_noon(T0, lon), LAT, lon).cos_zenith);
        let ts: Vec<i64> = (0..(12 * 1440) as i64).map(|i| T0 + i * NS_PER_MIN).collect();
        let values = ts
            .iter()
            .map(|&t| (100.0 * solar::haurwitz_ghi(solar::position(t, LAT, lon).cos_zenith) / peak).min(80.0))
            .collect();
        let mut meta = SeriesMeta::new("pv");
        meta.unit = Some("kW".into());
        meta.ac_capacity = Some(100.0);
        let f = SeriesFrame::with_default_quality(meta, ts, values).unwrap();
        let out = run(&f);
        assert_eq!(out.findings.len(), 1, "{:?}", out.findings);
        let e = &out.findings[0].evidence;
        assert_eq!(e["days"], 12);
        assert!((e["level"].as_f64().unwrap() - 80.0).abs() < 1e-6);
        let longest = e["longest_minutes"].as_f64().unwrap();
        assert!((300.0..=360.0).contains(&longest), "{longest}");
        assert_eq!(e["clipped_samples"], e["unflagged_samples"]);
        // The flat top is given in minutes, on the five-minute positions.
        assert_eq!(e["flat_top_from"].as_f64().unwrap() % 5.0, 0.0);
    }

    #[test]
    fn samples_out_of_order_and_repeated_change_nothing() {
        let f = plant(0.0, 80.0);
        let whole = run(&f);
        let mut shuffled = f.clone();
        shuffled.ts.reverse();
        shuffled.values.reverse();
        for i in [600, 601, 602] {
            shuffled.ts.push(f.ts[i]);
            shuffled.values.push(f.values[i]);
            shuffled.quality.push(f.quality[i]);
        }
        let ctx = CheckContext::from_frame(&f);
        assert_eq!(PvClipping::default().run(&shuffled, &ctx).unwrap(), whole);
    }

    #[test]
    fn the_affected_fraction_is_the_part_of_the_stretch_inside_the_window() {
        // The stretch covers days 5 to 25; a run over days 20 to 30 holds five of them.
        let f = plant(0.0, 80.0);
        let window = Window::new(T0 + 20 * NS_PER_DAY, T0 + 30 * NS_PER_DAY);
        let ctx = CheckContext { now_ns: window.end, window, profile: None, shut_in: None };
        let out = PvClipping::default().run(&f, &ctx).unwrap();
        assert_eq!(out.findings.len(), 1, "{:?}", out.findings);
        let x = &out.findings[0];
        assert_eq!((x.window.start, x.window.end), (T0 + 5 * NS_PER_DAY, T0 + 25 * NS_PER_DAY));
        assert!((x.score_impact - 0.1 * 0.5).abs() < 1e-9, "{}", x.score_impact);
        assert_eq!(out.metrics.last().map(|m| (m.name.as_str(), m.ts)), Some(("clipping_level", window.end)));
        // A window after the stretch holds none of it.
        let window = Window::new(T0 + 26 * NS_PER_DAY, T0 + 30 * NS_PER_DAY);
        let out = PvClipping::default()
            .run(&f, &CheckContext { now_ns: window.end, window, profile: None, shut_in: None });
        assert_eq!(out.unwrap().findings[0].score_impact, 0.0);
    }

    #[test]
    fn huge_parameters_give_no_output_and_no_overflow() {
        let f = plant(0.0, 80.0);
        for min_days in [usize::MAX, usize::MAX / 2 + 1, 1 << 40] {
            let out = run_with(serde_json::json!({"min_days": min_days}), &f);
            assert_eq!(out, CheckOutput::default(), "{min_days}");
        }
        // A flat top or a run of a hundred thousand days is never reached.
        let out = run_with(serde_json::json!({"min_flat": "100000d"}), &f);
        assert!(out.findings.is_empty() && level(&out).is_none());
        assert_eq!(shares(&out), vec![0.0; DAYS]);
        let out = run_with(serde_json::json!({"min_duration": "100000d"}), &f);
        assert!(out.findings.is_empty());
        assert!(level(&out).is_some() && shares(&out)[10] > 0.3);
        let out = run_with(serde_json::json!({"slope_max": 1e300, "power_min": 1e300}), &f);
        assert!(out.findings.is_empty() && level(&out).is_none());
        // Timestamps a day apart at the ends of the range are no neighbours on the curve.
        assert_eq!(flat_top(&[(i64::MIN, 0.9), (i64::MAX, 0.9)], 1.0, 15.0, 0.75, 0.01), None);
        assert_eq!(flat_top(&[], 1.0, 15.0, 0.75, 1.0), None);
    }

    #[test]
    fn a_flat_top_holds_both_ends_of_its_steps() {
        let top = |curve: &[(i64, f64)]| flat_top(curve, 1.0, 30.0, 0.75, 0.001);
        // Two neighbouring positions at the plateau are one flat step and two positions.
        assert_eq!(top(&[(20, 0.5), (21, 0.9), (22, 0.9), (23, 0.5)]), Some((1, 2)));
        assert_eq!(top(&[(3, 0.9), (4, 0.9), (5, 0.9), (7, 0.9), (8, 0.9)]), Some((0, 2)));
        // A position missing between them: no step, no flat top.
        assert_eq!(top(&[(20, 0.5), (21, 0.9), (23, 0.9), (24, 0.5)]), None);
        // Both ends of a step must be above `power_min`: a step down to a position below it,
        // flat by its slope, does not count.
        assert_eq!(flat_top(&[(3, 0.76), (4, 0.74), (5, 0.74)], 1.0, 30.0, 0.75, 0.01), None);
        assert_eq!(top(&[(3, 0.9), (4, 0.7), (5, 0.7)]), None);
        // One position alone is no top.
        assert_eq!(top(&[(3, 0.9)]), None);
    }

    /// `days` days of half-hourly power (kW, UTC days, no location) of a plant of 100 kW: 20 kW
    /// from 06:00 to 18:00, and `plateau` kW at the two positions starting at `at` (hours).
    fn two_positions(days: usize, at: [f64; 2], plateau: f64) -> SeriesFrame {
        let ts: Vec<i64> = (0..(days * 48) as i64).map(|i| T0 + i * 30 * NS_PER_MIN).collect();
        let values = (0..days * 48)
            .map(|i| {
                let hour = (i % 48) as f64 / 2.0;
                if at.contains(&hour) {
                    plateau
                } else if (6.0..18.0).contains(&hour) {
                    20.0
                } else {
                    0.0
                }
            })
            .collect();
        let mut meta = SeriesMeta::new("pv");
        meta.unit = Some("kW".into());
        meta.ac_capacity = Some(100.0);
        SeriesFrame::with_default_quality(meta, ts, values).unwrap()
    }

    #[test]
    fn two_adjacent_half_hour_positions_at_the_plateau_are_an_hour() {
        // 12:00 and 12:30 at 81 kW: one flat step, two positions, an hour.
        let out = run(&two_positions(12, [12.0, 12.5], 81.0));
        assert_eq!(level(&out), Some(81.0));
        assert_eq!(shares(&out), vec![2.0 / 24.0; 12]);
        assert_eq!(out.findings.len(), 1, "{:?}", out.findings);
        let e = &out.findings[0].evidence;
        assert_eq!((&e["flat_top_from"], &e["flat_top_to"]), (&720.0.into(), &780.0.into()));
        assert_eq!((&e["clipped_samples"], &e["longest_minutes"]), (&24.into(), &60.0.into()));
        // The same two positions with one at 20 kW between them: no flat top.
        let out = run(&two_positions(12, [12.0, 13.0], 81.0));
        assert_eq!(level(&out), None);
        assert_eq!(shares(&out), vec![0.0; 12]);
        assert!(out.findings.is_empty());
    }

    #[test]
    fn with_a_margin_of_0_samples_at_the_plateau_are_clipped() {
        // 81 / 100 × 100 is 81.00000000000001: the level is the mean of the values themselves.
        for (plateau, power_min) in [(81.0, 0.75), (56.0, 0.5)] {
            let f = two_positions(12, [12.0, 12.5], plateau);
            let out = run_with(serde_json::json!({"margin": 0, "power_min": power_min}), &f);
            assert_eq!(level(&out), Some(plateau));
            assert_eq!(shares(&out), vec![2.0 / 24.0; 12], "{plateau}");
            assert_eq!(out.findings.len(), 1, "{plateau}");
            assert_eq!(out.findings[0].evidence["level"], plateau);
            assert_eq!(out.findings[0].evidence["level_share"], plateau / 100.0);
            assert_eq!(out.findings[0].evidence["clipped_samples"], 24);
        }
        // A sample just below the plateau is not clipped at a margin of 0, and is at 1 %.
        let mut f = two_positions(12, [12.0, 12.5], 81.0);
        for day in 0..12 {
            f.values[day * 48 + 26] = 80.5; // 13:00
        }
        let out = run_with(serde_json::json!({"margin": 0}), &f);
        assert_eq!(out.findings[0].evidence["clipped_samples"], 24);
        assert_eq!(run(&f).findings[0].evidence["clipped_samples"], 36);
    }

    #[test]
    fn bad_params_are_invalid() {
        let f = plant(0.0, 80.0);
        let ctx = CheckContext::from_frame(&f);
        for (params, message) in [
            (serde_json::json!({"slope_max": 0}), "slope_max must be"),
            (serde_json::json!({"slope_max": -0.1}), "slope_max must be"),
            (serde_json::json!({"power_min": 0}), "power_min must be"),
            (serde_json::json!({"power_quantile": 0}), "power_quantile must be"),
            (serde_json::json!({"power_quantile": 1.5}), "power_quantile must be"),
            (serde_json::json!({"margin": -0.1}), "margin must be"),
            (serde_json::json!({"margin": 1}), "margin must be"),
            (serde_json::json!({"min_days": 0}), "min_days must be"),
            (serde_json::json!({"min_flat": "soon"}), "cannot parse duration"),
            (serde_json::json!({"min_flat": "0m"}), "min_flat must be"),
            (serde_json::json!({"min_flat": ""}), "cannot parse duration"),
            (serde_json::json!({"min_duration": "soon"}), "cannot parse duration"),
        ] {
            let check: PvClipping = serde_json::from_value(params).unwrap();
            let err = check.run(&f, &ctx).unwrap_err();
            assert!(matches!(err, Error::InvalidParams { .. }) && err.to_string().contains(message), "{err}");
        }
        for params in [serde_json::json!({"min_days": -1}), serde_json::json!({"severity": "huge"})] {
            assert!(matches!(crate::Registry::build(ID, &params), Err(Error::InvalidParams { .. })));
        }
        // The parameters are checked before the series is looked at.
        let mut other = f.clone();
        other.meta.unit = Some("degC".into());
        let check: PvClipping = serde_json::from_value(serde_json::json!({"margin": 2})).unwrap();
        assert!(check.run(&other, &ctx).is_err());
    }
}
