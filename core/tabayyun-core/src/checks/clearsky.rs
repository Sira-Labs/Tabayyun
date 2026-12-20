//! `energy.pv.clearsky` — clear-sky exceedance and daily insolation plausibility for global
//! horizontal irradiance (catalogue #31, spec 064).
//!
//! The clear-sky model is the Haurwitz GHI of `solar.rs`, the same one the clear-sky index
//! metric of check 27 uses. Two rules:
//!
//! - `clearsky_exceedance`: a usable GHI sample whose ratio over the clear-sky model exceeds
//!   `csi_max` at a zenith below `zenith_max` (pvanalytics' `clearsky_limits`). The clear-sky
//!   GHI of a sample is the mean of the model over the expected interval that holds it (the
//!   larger of the interval starting at the sample and the one ending at it), so a sample that
//!   is an interval average — labelled at its start or at its end, as SCADA and NSRDB records
//!   are — is not above the model for the sun's movement within the interval.
//! - `insolation_low` / `insolation_high`: on a solar day of the site the measured
//!   insolation (sum of usable daylight samples, each weighted by the time to the next usable
//!   sample capped at the expected interval) over the clear-sky insolation (sum of the model
//!   over the expected interval grid positions that hold a usable daylight sample) lies
//!   outside [`insolation_min`, `insolation_max`]
//!   (pvanalytics' `daily_insolation_limits`). A day is judged only when at least
//!   `min_coverage` of its expected daylight samples are there.

use super::irradiance_limits::{is_irradiance_unit, NOT_IRRADIANCE};
use super::{duration_param, expected_interval, metric, Check, CheckContext, CheckOutput};
use crate::cross::num;
use crate::error::{Error, Result};
use crate::finding::{Dimension, Finding, Severity, Window};
use crate::frame::{IrradianceComponent, SeriesFrame};
use crate::solar;
use crate::time::{format_duration, format_utc, NS_PER_HOUR};
use serde::{Deserialize, Serialize};
use std::collections::BTreeMap;

pub const ID: &str = "energy.pv.clearsky";
/// Why the check did not run on a series of another irradiance component.
pub const NOT_GHI: &str = "only global horizontal irradiance is judged";
/// Finest and coarsest expected interval at which the day's grid is drawn.
const MIN_INTERVAL: i64 = 1_000_000_000;
const MAX_INTERVAL: i64 = 60 * 60 * 1_000_000_000;
/// The sun is above the horizon below this zenith, in degrees.
const SUNRISE_ZENITH: f64 = 90.0;
/// Sub-steps of one expected interval for the mean of the clear-sky model over the interval:
/// a quarter of an interval is ten minutes at most, in which the sun moves by a few degrees.
const MODEL_SUBSTEPS: i64 = 4;

/// Mean Haurwitz GHI over `[from, from + interval)`, W/m²: the clear-sky value of a sample
/// that is the average over its interval. Midpoint rule with `MODEL_SUBSTEPS` sub-steps.
fn interval_ghi(from: i64, interval: i64, lat: f64, lon: f64) -> f64 {
    let step = interval / MODEL_SUBSTEPS;
    let mut sum = 0.0;
    for s in 0..MODEL_SUBSTEPS {
        let mid = from.saturating_add(s * step + step / 2);
        sum += solar::haurwitz_ghi(solar::position(mid, lat, lon).cos_zenith);
    }
    sum / MODEL_SUBSTEPS as f64
}

/// The clear-sky GHI a sample is compared with: the larger of the mean of the model over the
/// expected interval that starts at the sample and the mean over the interval that ends at
/// it. A sample that is the mean of the clear-sky model over its interval, labelled at its
/// start or at its end, is therefore not above the model for the sun's movement within the
/// interval; an instantaneous sample is compared with the brighter of the two neighbouring
/// interval means.
fn reference_ghi(ts: i64, interval: i64, lat: f64, lon: f64) -> f64 {
    interval_ghi(ts, interval, lat, lon).max(interval_ghi(ts.saturating_sub(interval), interval, lat, lon))
}

/// Whether a solar day `start..end` has any expected daylight position at all, without
/// integrating the day's whole grid: the grid point nearest the middle of the solar day (the
/// sun is highest there) is asked for its zenith. An empty day in a record that spans years
/// therefore costs one solar position instead of one per interval.
fn has_daylight(start: i64, end: i64, interval: i64, lat: f64, lon: f64) -> bool {
    let mid = (i128::from(start) + i128::from(end)) / 2;
    let steps = (mid - i128::from(start)) / i128::from(interval);
    let t = i128::from(start) + steps * i128::from(interval);
    solar::position(t as i64, lat, lon).zenith_deg < SUNRISE_ZENITH
}

#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(default)]
pub struct ClearSky {
    /// Largest clear-sky index (measured over clear-sky GHI) a sample may have.
    pub csi_max: f64,
    /// Zenith (degrees) below which the clear-sky index is judged.
    pub zenith_max: f64,
    /// Shortest episode above `csi_max` that is reported; empty: one sample.
    pub min_duration: String,
    /// Smallest daily measured over clear-sky insolation.
    pub insolation_min: f64,
    /// Largest daily measured over clear-sky insolation.
    pub insolation_max: f64,
    /// Share of the expected daylight samples a judged day needs.
    pub min_coverage: f64,
    pub severity: Severity,
}

impl Default for ClearSky {
    fn default() -> Self {
        Self {
            csi_max: 1.10,
            zenith_max: 80.0,
            min_duration: "30m".into(),
            insolation_min: 0.4,
            insolation_max: 1.25,
            min_coverage: 0.8,
            severity: Severity::High,
        }
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
enum Rule {
    Low,
    High,
}

impl Rule {
    fn as_str(self) -> &'static str {
        match self {
            Rule::Low => "insolation_low",
            Rule::High => "insolation_high",
        }
    }
}

/// Why a solar day was flagged, and its numbers.
#[derive(Debug, Clone, Copy)]
struct DayFlag {
    day: i64,
    day_start: i64,
    rule: Rule,
    ratio: f64,
    measured: f64,
    clearsky: f64,
}

impl ClearSky {
    /// Refuses parameters that would make a judgement meaningless; returns `min_duration`.
    pub(crate) fn validate(&self) -> Result<i64> {
        let invalid = |reason: &str| Error::InvalidParams { check: ID.into(), reason: reason.into() };
        if !(self.csi_max.is_finite() && self.csi_max > 0.0) {
            return Err(invalid("csi_max must be a number above 0"));
        }
        if !(0.0..=SUNRISE_ZENITH).contains(&self.zenith_max) {
            return Err(invalid("zenith_max must be within 0..90 degrees"));
        }
        if !(self.insolation_min.is_finite() && self.insolation_min > 0.0) {
            return Err(invalid("insolation_min must be a number above 0"));
        }
        if !(self.insolation_max.is_finite() && self.insolation_max >= self.insolation_min) {
            return Err(invalid("insolation_max must be at least insolation_min"));
        }
        if !(self.min_coverage.is_finite() && self.min_coverage > 0.0 && self.min_coverage <= 1.0) {
            return Err(invalid("min_coverage must be above 0 and at most 1"));
        }
        if self.min_duration.trim().is_empty() {
            return Ok(0);
        }
        Ok(duration_param(ID, "min_duration", &self.min_duration)?.max(0))
    }

    fn summary_exceedance(
        value: f64,
        clearsky: f64,
        ratio: f64,
        zenith: f64,
        ts: i64,
        samples: usize,
        window: Window,
    ) -> String {
        let span = if samples == 1 {
            "1 sample".to_string()
        } else {
            format!("{samples} samples over {}", format_duration(window.duration()))
        };
        format!(
            "GHI of {} W/m² at {} is {} times the clear-sky GHI of {} W/m² at a zenith of {}° \
             ({span})",
            num(value),
            format_utc(ts),
            num(ratio),
            num(clearsky),
            num(zenith)
        )
    }

    fn summary_day(flag: &DayFlag, days: usize, window: Window, limit: f64) -> String {
        let direction = match flag.rule {
            Rule::Low => "below",
            Rule::High => "above",
        };
        let span = if days == 1 {
            format!("on {}", format_utc(flag.day_start))
        } else {
            format!("over {days} days from {} to {}", format_utc(window.start), format_utc(window.end))
        };
        format!(
            "Insolation of GHI {span} is at worst {} % of the clear-sky insolation ({direction} the \
             limit of {} %), measured on {}: {} Wh/m² against {} Wh/m² of clear sky",
            num(flag.ratio * 100.0),
            num(limit * 100.0),
            format_utc(flag.day_start),
            num(flag.measured),
            num(flag.clearsky)
        )
    }
}

impl Check for ClearSky {
    fn id(&self) -> &'static str {
        ID
    }
    fn dimension(&self) -> Dimension {
        Dimension::Validity
    }
    fn default_severity(&self) -> Severity {
        self.severity
    }

    fn run(&self, frame: &SeriesFrame, ctx: &CheckContext) -> Result<CheckOutput> {
        let min_duration = self.validate()?;
        let mut out = CheckOutput::default();
        if !is_irradiance_unit(frame.meta.unit.as_deref()) {
            out.skipped.push((ID.into(), NOT_IRRADIANCE.into()));
            return Ok(out);
        }
        if matches!(
            frame.meta.irradiance_component,
            Some(IrradianceComponent::Dni | IrradianceComponent::Dhi | IrradianceComponent::Poa)
        ) {
            out.skipped.push((ID.into(), NOT_GHI.into()));
            return Ok(out);
        }
        let Some((lat, lon)) = frame.meta.location() else {
            return Err(Error::MissingMetadata { check: ID.into(), field: "latitude" });
        };
        let (f, _) = frame.normalized();
        if f.is_empty() {
            return Ok(out);
        }
        let Some(interval) = expected_interval(&f, ctx).filter(|i| (MIN_INTERVAL..=MAX_INTERVAL).contains(i))
        else {
            return Ok(out);
        };
        let follows = |a: i64, b: i64| b.abs_diff(a) <= (interval as u64) + (interval as u64) / 2;
        let usable = |i: usize| f.values[i].is_finite() && f.quality[i].is_usable();

        // Rule 1: samples above the clear-sky index limit.
        let mut ratios: Vec<Option<(f64, f64, f64)>> = Vec::with_capacity(f.len()); // (ratio, clearsky, zenith)
        for i in 0..f.len() {
            if !usable(i) {
                ratios.push(None);
                continue;
            }
            let pos = solar::position(f.ts[i], lat, lon);
            if pos.zenith_deg >= self.zenith_max {
                ratios.push(None);
                continue;
            }
            let clearsky = reference_ghi(f.ts[i], interval, lat, lon);
            if clearsky <= 0.0 {
                ratios.push(None);
                continue;
            }
            let ratio = f.values[i] / clearsky;
            if ratio > self.csi_max {
                ratios.push(Some((ratio, clearsky, pos.zenith_deg)));
            } else {
                ratios.push(None);
            }
        }
        let mut i = 0;
        while i < f.len() {
            let Some((..)) = ratios[i] else {
                i += 1;
                continue;
            };
            let s = i;
            while i + 1 < f.len() && ratios[i + 1].is_some() && follows(f.ts[i], f.ts[i + 1]) {
                i += 1;
            }
            let (e, window) = (i + 1, Window::new(f.ts[s], f.ts[i].saturating_add(interval)));
            i += 1;
            if window.duration() < min_duration {
                continue;
            }
            let (worst, (ratio, clearsky, zenith)) = (s..e)
                .filter_map(|k| ratios[k].map(|r| (k, r)))
                .fold((s, ratios[s].unwrap()), |best, cur| if cur.1 .0 > best.1 .0 { cur } else { best });
            out.findings.push(Finding::new(
                ID,
                &f.meta.id,
                Dimension::Validity,
                self.severity,
                window,
                ctx.window.overlap_fraction(&window),
                Self::summary_exceedance(
                    f.values[worst],
                    clearsky,
                    ratio,
                    zenith,
                    f.ts[worst],
                    e - s,
                    window,
                ),
                serde_json::json!({
                    "rule": "clearsky_exceedance", "samples": e - s,
                    "worst_value": f.values[worst], "worst_clearsky": clearsky,
                    "worst_ratio": ratio, "limit": self.csi_max,
                    "worst_ts": f.ts[worst], "zenith_at_worst": zenith,
                    "latitude": lat, "longitude": lon,
                }),
            ));
        }

        // Rule 2: daily insolation against the clear-sky day.
        let mut days: BTreeMap<i64, (usize, usize)> = BTreeMap::new(); // day -> (from, to)
        let mut s = 0;
        while s < f.len() {
            let day = solar::solar_day(f.ts[s], lon);
            let mut e = s + 1;
            while e < f.len() && solar::solar_day(f.ts[e], lon) == day {
                e += 1;
            }
            days.insert(day, (s, e));
            s = e;
        }
        // A sample counts with the time to the next usable sample, at most the expected
        // interval: a series finer than its declared cadence is not counted twice.
        let mut next_usable: Vec<Option<i64>> = vec![None; f.len()];
        let mut next: Option<i64> = None;
        for i in (0..f.len()).rev() {
            next_usable[i] = next;
            if usable(i) {
                next = Some(f.ts[i]);
            }
        }
        // Every solar day between the first and the last has its coverage, also a day without a
        // sample at all. A day without samples costs one solar position (see `has_daylight`),
        // not its whole grid, so an empty day in a long record is cheap.
        let mut day_list: Vec<i64> = Vec::new();
        if let (Some(&first), Some(&last)) = (days.keys().next(), days.keys().next_back()) {
            day_list.extend(first..=last);
        }
        let mut flagged: Vec<DayFlag> = Vec::new();
        for day in day_list {
            let start = solar::solar_day_start(day, lon);
            let end = solar::solar_day_start(day.saturating_add(1), lon);
            let Some(&(from, to)) = days.get(&day) else {
                if has_daylight(start, end, interval, lat, lon) {
                    out.metrics.push(metric(ID, &f, "daylight_coverage", start, 0.0));
                }
                continue;
            };
            // Expected daylight positions and the model's GHI at every grid position of the
            // day (0 at night): the clear-sky insolation of the day and of the positions a
            // sample holds.
            let mut expected = 0usize;
            let mut grid: Vec<f64> = Vec::new();
            let mut t = i128::from(start);
            let end_bound = i128::from(end);
            while t < end_bound {
                let pos = solar::position(t as i64, lat, lon);
                let ghi =
                    if pos.zenith_deg < SUNRISE_ZENITH { solar::haurwitz_ghi(pos.cos_zenith) } else { 0.0 };
                if ghi > 0.0 {
                    expected += 1;
                }
                grid.push(ghi);
                t += i128::from(interval);
            }
            if expected == 0 {
                continue;
            }
            // The coverage counts the expected grid positions that hold a usable daylight
            // sample: samples finer than the declared interval fill a position once. A
            // position is a daylight one by its grid point, so a sample just past sunrise in
            // the position before its grid point does not fill a night position.
            let mut occupied = 0usize;
            let mut last_index: Option<usize> = None;
            let mut measured_wh = 0.0f64;
            let mut clearsky_wh = 0.0f64;
            for k in from..to {
                if !usable(k) {
                    continue;
                }
                let pos = solar::position(f.ts[k], lat, lon);
                if pos.zenith_deg >= SUNRISE_ZENITH {
                    continue;
                }
                let index = ((i128::from(f.ts[k]) - i128::from(start)) / i128::from(interval)) as usize;
                if last_index != Some(index) {
                    last_index = Some(index);
                    if let Some(&ghi) = grid.get(index) {
                        if ghi > 0.0 {
                            occupied += 1;
                            clearsky_wh += ghi * interval as f64 / NS_PER_HOUR as f64;
                        }
                    }
                }
                let spacing = next_usable[k].map_or(interval, |t| t.saturating_sub(f.ts[k]).max(0));
                measured_wh += f.values[k] * spacing.min(interval) as f64 / NS_PER_HOUR as f64;
            }
            let coverage = occupied as f64 / expected as f64;
            out.metrics.push(metric(ID, &f, "daylight_coverage", start, coverage));
            if coverage < self.min_coverage || clearsky_wh <= 0.0 {
                continue;
            }
            // Measured over the clear sky of the positions that hold a sample: a day with a
            // gap is compared with the sky of the energy it covers, not with the whole day.
            let ratio = measured_wh / clearsky_wh;
            out.metrics.push(metric(ID, &f, "insolation_ratio", start, ratio));
            let rule = if ratio < self.insolation_min {
                Some(Rule::Low)
            } else if ratio > self.insolation_max {
                Some(Rule::High)
            } else {
                None
            };
            if let Some(rule) = rule {
                flagged.push(DayFlag {
                    day,
                    day_start: start,
                    rule,
                    ratio,
                    measured: measured_wh,
                    clearsky: clearsky_wh,
                });
            }
        }
        // Consecutive flagged solar days of one rule are one finding.
        let mut k = 0;
        while k < flagged.len() {
            let first = flagged[k];
            let mut last = k;
            while last + 1 < flagged.len()
                && flagged[last + 1].rule == first.rule
                && i128::from(flagged[last + 1].day) - i128::from(flagged[last].day) == 1
            {
                last += 1;
            }
            let stretch = &flagged[k..=last];
            k = last + 1;
            let window = Window::new(
                solar::solar_day_start(first.day, lon),
                solar::solar_day_start(stretch[stretch.len() - 1].day.saturating_add(1), lon),
            );
            let worst = stretch.iter().copied().fold(first, |best, cur| match first.rule {
                Rule::Low if cur.ratio < best.ratio => cur,
                Rule::High if cur.ratio > best.ratio => cur,
                _ => best,
            });
            let limit = match first.rule {
                Rule::Low => self.insolation_min,
                Rule::High => self.insolation_max,
            };
            out.findings.push(Finding::new(
                ID,
                &f.meta.id,
                Dimension::Validity,
                self.severity,
                window,
                ctx.window.overlap_fraction(&window),
                Self::summary_day(&worst, stretch.len(), window, limit),
                serde_json::json!({
                    "rule": first.rule.as_str(), "days": stretch.len(),
                    "worst_ratio": worst.ratio, "worst_day": worst.day_start,
                    "worst_measured": worst.measured, "worst_clearsky": worst.clearsky,
                    "limit": limit, "from": window.start, "to": window.end,
                    "latitude": lat, "longitude": lon,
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
    use crate::solar::testutil::sky;
    use crate::time::{NS_PER_MIN, NS_PER_SEC};

    const T0: i64 = 1_718_841_600 * NS_PER_SEC; // 2024-06-20T00:00Z
    const STEP: i64 = 10 * NS_PER_MIN;
    const DAYS: usize = 3;
    const PER_DAY: usize = 144;
    const N: usize = DAYS * PER_DAY;
    const LAT: f64 = 48.137;
    const LON: f64 = 11.575;

    /// Three UTC days of ten-minute clear-sky GHI at Munich, 20–22 June 2024.
    fn site() -> SeriesFrame {
        let ts: Vec<i64> = (0..N as i64).map(|i| T0 + i * STEP).collect();
        let values = ts.iter().map(|&t| sky(t, LAT, LON, 0.15).0).collect();
        let mut meta = SeriesMeta::new("ghi");
        meta.unit = Some("W/m2".into());
        (meta.latitude, meta.longitude) = (Some(LAT), Some(LON));
        SeriesFrame::with_default_quality(meta, ts, values).unwrap()
    }

    fn run_with(params: serde_json::Value, f: &SeriesFrame) -> CheckOutput {
        let mut all = serde_json::json!({"min_duration": ""});
        all.as_object_mut().unwrap().extend(params.as_object().cloned().unwrap());
        let check: ClearSky = serde_json::from_value(all).unwrap();
        check.run(f, &CheckContext::from_frame(f)).unwrap()
    }

    fn run(f: &SeriesFrame) -> CheckOutput {
        run_with(serde_json::json!({}), f)
    }

    fn metric_values(out: &CheckOutput, name: &str) -> Vec<f64> {
        out.metrics.iter().filter(|m| m.name == name).map(|m| m.value).collect()
    }

    #[test]
    fn a_clear_sky_site_passes_with_ratios_near_one() {
        let f = site();
        let out = run(&f);
        assert!(out.findings.is_empty(), "{:?}", out.findings);
        assert!(out.skipped.is_empty());
        let ratios = metric_values(&out, "insolation_ratio");
        assert_eq!(ratios.len(), DAYS, "{ratios:?}");
        assert!(ratios.iter().all(|r| (r - 1.0).abs() < 0.02), "{ratios:?}");
        let cover = metric_values(&out, "daylight_coverage");
        // Three solar days with daylight and one edge of the frame that is night only.
        assert_eq!(cover.len(), DAYS + 1, "{cover:?}");
        assert!(cover[..DAYS].iter().all(|c| *c > 0.95), "{cover:?}");
        assert_eq!(cover[DAYS], 0.0);
        // A day is flagged neither by the exceedance rule: the clear-sky index is 1.
        let mut f = site();
        f.values.iter_mut().for_each(|v| *v *= 1.05);
        assert!(run(&f).findings.is_empty(), "1.05 times the model passes");
    }

    #[test]
    fn ghi_above_the_clear_sky_index_gives_one_finding_with_the_worst_sample() {
        let mut f = site();
        let noon = PER_DAY + 67; // 11:10Z, near solar noon
        f.values[noon..noon + 6].iter_mut().for_each(|v| *v *= 1.5);
        let out = run(&f);
        let exceed: Vec<&Finding> =
            out.findings.iter().filter(|x| x.evidence["rule"] == "clearsky_exceedance").collect();
        assert_eq!(exceed.len(), 1, "{:?}", out.findings);
        let x = exceed[0];
        assert_eq!((x.dimension, x.severity), (Dimension::Validity, Severity::High));
        assert_eq!((x.window.start, x.window.end), (T0 + noon as i64 * STEP, T0 + (noon as i64 + 6) * STEP));
        assert_eq!(x.evidence["samples"], 6);
        // The reference is the mean of the model over the sample's interval, within a fraction
        // of a percent of the model at the sample: 1.5 times the model is 1.5 times it.
        let ratio = x.evidence["worst_ratio"].as_f64().unwrap();
        assert!((ratio - 1.5).abs() < 0.02, "{ratio}");
        assert_eq!(x.evidence["limit"], 1.1);
        assert_eq!(x.evidence["latitude"], LAT);
        assert!(x.summary.contains("times the clear-sky GHI"), "{}", x.summary);
        // Thirty minutes are the default (three samples); twenty are not enough.
        let mut short = site();
        short.values[noon..noon + 2].iter_mut().for_each(|v| *v *= 1.5);
        assert!(ClearSky::default()
            .run(&short, &CheckContext::from_frame(&short))
            .unwrap()
            .findings
            .iter()
            .all(|f| f.evidence["rule"] != "clearsky_exceedance"));
        assert_eq!(run(&short).findings.len(), 1);
        // The daily ratio of the day is still inside the insolation limits.
        assert!(out.findings.iter().all(|x| x.evidence["rule"] == "clearsky_exceedance"));
    }

    #[test]
    fn daily_insolation_outside_the_limits_gives_low_and_high_findings() {
        let mut f = site();
        // Day 2 at 25 % of the clear-sky day: only the daylight samples are scaled.
        for (k, v) in f.values.iter_mut().enumerate().take(2 * PER_DAY).skip(PER_DAY) {
            let t = T0 + k as i64 * STEP;
            if solar::position(t, LAT, LON).zenith_deg < 90.0 {
                *v *= 0.25;
            }
        }
        let out = run(&f);
        let low: Vec<&Finding> =
            out.findings.iter().filter(|x| x.evidence["rule"] == "insolation_low").collect();
        assert_eq!(low.len(), 1, "{:?}", out.findings);
        let x = low[0];
        assert_eq!(x.evidence["days"], 1);
        let ratio = x.evidence["worst_ratio"].as_f64().unwrap();
        assert!((ratio - 0.25).abs() < 0.02, "{ratio}");
        assert_eq!(x.evidence["limit"], 0.4);
        assert_eq!(
            x.evidence["worst_day"],
            solar::solar_day_start(solar::solar_day(T0 + PER_DAY as i64 * STEP, LON), LON)
        );
        assert!(x.summary.contains("25"), "{}", x.summary);
        assert!(
            x.evidence["worst_measured"].as_f64().unwrap() < x.evidence["worst_clearsky"].as_f64().unwrap()
        );

        // A day at 1.4 times the clear-sky model gives the high rule; three days in a row
        // are one finding with three days.
        let mut f = site();
        for v in f.values.iter_mut() {
            if *v > 0.0 {
                *v *= 1.4;
            }
        }
        let out = run(&f);
        let high: Vec<&Finding> =
            out.findings.iter().filter(|x| x.evidence["rule"] == "insolation_high").collect();
        assert_eq!(
            high.len(),
            1,
            "{:?}",
            out.findings.iter().map(|f| f.evidence["rule"].clone()).collect::<Vec<_>>()
        );
        assert_eq!(high[0].evidence["days"], 3);
        assert!((high[0].evidence["worst_ratio"].as_f64().unwrap() - 1.4).abs() < 0.02);
        assert_eq!(high[0].evidence["limit"], 1.25);
    }

    #[test]
    fn a_day_with_too_few_daylight_samples_is_not_judged() {
        let mut f = site();
        // Drop every other daylight sample of day 1 (3 hours missing) and darken the rest.
        for (k, v) in f.values.iter_mut().enumerate().take(2 * PER_DAY).skip(PER_DAY) {
            let t = T0 + k as i64 * STEP;
            if solar::position(t, LAT, LON).zenith_deg < 90.0 {
                *v *= 0.2;
                if k % 4 == 0 {
                    *v = f64::NAN;
                }
            }
        }
        let out = run(&f);
        assert!(out.findings.iter().all(|x| x.evidence["rule"] != "insolation_low"), "{:?}", out.findings);
        let ratios: Vec<&crate::finding::Metric> =
            out.metrics.iter().filter(|m| m.name == "insolation_ratio").collect();
        assert_eq!(ratios.len(), 2, "{ratios:?}");
        let cover: Vec<f64> = metric_values(&out, "daylight_coverage");
        assert_eq!(cover.len(), DAYS + 1, "{cover:?}");
        assert!(cover[1] < 0.8, "{cover:?}");
        assert!(cover[0] > 0.95 && cover[2] > 0.95);
    }

    #[test]
    fn other_components_units_and_locations_are_skipped_or_reported() {
        let f = site();
        let ctx = CheckContext::from_frame(&f);
        for component in [IrradianceComponent::Dni, IrradianceComponent::Dhi, IrradianceComponent::Poa] {
            let mut other = f.clone();
            other.meta.irradiance_component = Some(component);
            let out = ClearSky::default().run(&other, &ctx).unwrap();
            assert_eq!(out.skipped, vec![(ID.to_string(), NOT_GHI.to_string())]);
            assert!(out.findings.is_empty() && out.metrics.is_empty());
        }
        let mut ghi = f.clone();
        ghi.meta.irradiance_component = Some(IrradianceComponent::Ghi);
        assert!(ClearSky::default().run(&ghi, &ctx).unwrap().skipped.is_empty());
        let mut kw = f.clone();
        kw.meta.unit = Some("kW".into());
        assert_eq!(
            ClearSky::default().run(&kw, &ctx).unwrap().skipped,
            vec![(ID.to_string(), NOT_IRRADIANCE.to_string())]
        );
        let mut nowhere = f.clone();
        (nowhere.meta.latitude, nowhere.meta.longitude) = (None, None);
        let err = ClearSky::default().run(&nowhere, &ctx).unwrap_err();
        assert!(matches!(err, Error::MissingMetadata { ref check, field: "latitude" } if check == ID));
    }

    #[test]
    fn a_site_at_another_longitude_keeps_the_same_solar_days() {
        // The same local curve at 150°E: shifted in UTC by the longitude difference, the
        // daily ratios of the solar days stay the same.
        let f = site();
        let lon: f64 = 150.0;
        let shift_ns = -(((lon - LON) / 15.0 * 3600.0 * 1e9) as i64);
        let ts: Vec<i64> = f.ts.iter().map(|&t| t + shift_ns).collect();
        let mut meta = f.meta.clone();
        meta.longitude = Some(lon);
        let east = SeriesFrame::with_default_quality(meta, ts, f.values.clone()).unwrap();
        let out = run(&east);
        assert!(out.findings.is_empty(), "{:?}", out.findings);
        let ratios = metric_values(&out, "insolation_ratio");
        assert_eq!(ratios.len(), DAYS);
        assert!(ratios.iter().all(|r| (r - 1.0).abs() < 0.02), "{ratios:?}");
    }

    #[test]
    fn without_an_expected_interval_in_range_nothing_is_given() {
        let f = site();
        let ctx = CheckContext::from_frame(&f);
        // Two samples an hour and a half apart: the expected interval is out of range.
        let meta = f.meta.clone();
        let far = SeriesFrame::with_default_quality(meta, vec![T0, T0 + 90 * NS_PER_MIN], vec![100.0, 200.0])
            .unwrap();
        let out = ClearSky::default().run(&far, &ctx).unwrap();
        assert!(out.findings.is_empty() && out.metrics.is_empty());
        let empty = SeriesFrame::with_default_quality(f.meta.clone(), vec![], vec![]).unwrap();
        assert_eq!(ClearSky::default().run(&empty, &ctx).unwrap(), CheckOutput::default());
    }

    #[test]
    fn a_solar_day_without_samples_has_zero_coverage_and_is_not_judged() {
        let f = site();
        let target = solar::solar_day(T0 + PER_DAY as i64 * STEP, LON);
        let keep: Vec<usize> = (0..N).filter(|&k| solar::solar_day(f.ts[k], LON) != target).collect();
        let ts: Vec<i64> = keep.iter().map(|&k| f.ts[k]).collect();
        let values: Vec<f64> = keep.iter().map(|&k| f.values[k]).collect();
        let gapped = SeriesFrame::with_default_quality(f.meta.clone(), ts, values).unwrap();
        let out = run(&gapped);
        let start = solar::solar_day_start(target, LON);
        let m = out
            .metrics
            .iter()
            .find(|m| m.name == "daylight_coverage" && m.ts == start)
            .expect("coverage of the missing day");
        assert_eq!(m.value, 0.0);
        assert!(out.findings.is_empty(), "{:?}", out.findings);
        assert_eq!(metric_values(&out, "insolation_ratio").len(), 2);
    }

    #[test]
    fn samples_finer_than_the_declared_interval_are_not_counted_twice() {
        // Thirty-minute samples under a declared hourly interval: each counts with its own
        // spacing, so the daily ratio stays at 1 instead of doubling.
        const HALF: i64 = 30 * NS_PER_MIN;
        let n = 3 * 48;
        let ts: Vec<i64> = (0..n as i64).map(|i| T0 + i * HALF).collect();
        let values: Vec<f64> = ts.iter().map(|&t| sky(t, LAT, LON, 0.15).0).collect();
        let mut meta = SeriesMeta::new("ghi");
        meta.unit = Some("W/m2".into());
        (meta.latitude, meta.longitude) = (Some(LAT), Some(LON));
        meta.expected_interval_ns = Some(NS_PER_HOUR);
        let f = SeriesFrame::with_default_quality(meta, ts, values).unwrap();
        let out = run(&f);
        assert!(out.findings.is_empty(), "{:?}", out.findings);
        let ratios = metric_values(&out, "insolation_ratio");
        assert_eq!(ratios.len(), 3, "{ratios:?}");
        assert!(ratios.iter().all(|r| (r - 1.0).abs() < 0.05), "{ratios:?}");
    }

    /// Three UTC days of interval means of the clear-sky model itself at Munich, labelled at
    /// the start (`label_end` false) or at the end of each interval.
    fn averaged_site(interval: i64, label_end: bool) -> SeriesFrame {
        const SUB: i64 = 48;
        let per_day = (24 * NS_PER_HOUR / interval) as usize;
        let n = DAYS * per_day;
        let mut ts = Vec::with_capacity(n);
        let mut values = Vec::with_capacity(n);
        for i in 0..n as i64 {
            let from = T0 + i * interval;
            let mut sum = 0.0;
            for s in 0..SUB {
                sum += sky(from + (2 * s + 1) * interval / (2 * SUB), LAT, LON, 0.15).0;
            }
            ts.push(if label_end { from + interval } else { from });
            values.push(sum / SUB as f64);
        }
        let mut meta = SeriesMeta::new("ghi");
        meta.unit = Some("W/m2".into());
        (meta.latitude, meta.longitude) = (Some(LAT), Some(LON));
        SeriesFrame::with_default_quality(meta, ts, values).unwrap()
    }

    #[test]
    fn clear_sky_means_over_the_interval_are_not_a_clearsky_exceedance() {
        // 15-minute and hourly means of the clear-sky model itself, labelled at the start or at
        // the end of their interval: morning and evening hours sit above the model at their own
        // instant, but not above the model averaged over the interval, so nothing is reported
        // and the daily ratios stay near 1.
        for &(interval, name) in &[(15 * NS_PER_MIN, "15m"), (NS_PER_HOUR, "1h")] {
            for &label_end in &[false, true] {
                let f = averaged_site(interval, label_end);
                let out = run(&f);
                assert!(out.findings.is_empty(), "{name} label_end={label_end}: {:?}", out.findings);
                let ratios = metric_values(&out, "insolation_ratio");
                assert_eq!(ratios.len(), DAYS, "{name} label_end={label_end}: {ratios:?}");
                assert!(
                    ratios.iter().all(|r| (r - 1.0).abs() < 0.03),
                    "{name} label_end={label_end}: {ratios:?}"
                );
            }
        }
        // The same series at 1.5 times the model is still reported.
        let mut doubled = averaged_site(NS_PER_HOUR, false);
        doubled.values.iter_mut().for_each(|v| *v *= 1.5);
        let out = run(&doubled);
        let exceed: Vec<&Finding> =
            out.findings.iter().filter(|x| x.evidence["rule"] == "clearsky_exceedance").collect();
        assert_eq!(exceed.len(), DAYS, "{:?}", out.findings);
        for x in exceed {
            let ratio = x.evidence["worst_ratio"].as_f64().unwrap();
            assert!((ratio - 1.5).abs() < 0.05, "{ratio}");
        }
        // The daily insolation of the same series is 1.5 times the clear-sky day as well.
        assert!(out.findings.iter().any(|x| x.evidence["rule"] == "insolation_high"), "{:?}", out.findings);
    }

    #[test]
    fn a_clear_day_with_a_gap_is_not_judged_low_for_the_energy_it_is_missing() {
        // A clear-sky day with 17 % of its daylight samples missing around noon: the coverage
        // of 0.83 still judges it, and the ratio compares the measured energy with the clear
        // sky of the positions that hold a sample — about 1, not 0.7.
        let mut f = site();
        let day = solar::solar_day(T0 + PER_DAY as i64 * STEP, LON);
        let start = solar::solar_day_start(day, LON);
        let end = solar::solar_day_start(day.saturating_add(1), LON);
        let daylight: Vec<usize> = (0..N)
            .filter(|&k| {
                f.ts[k] >= start
                    && f.ts[k] < end
                    && solar::position(f.ts[k], LAT, LON).zenith_deg < SUNRISE_ZENITH
            })
            .collect();
        let from = daylight.len() * 40 / 100;
        let n = daylight.len() * 17 / 100;
        for &k in &daylight[from..from + n] {
            f.values[k] = f64::NAN;
        }
        let out = run(&f);
        assert!(out.findings.is_empty(), "{:?}", out.findings);
        let ratio = out
            .metrics
            .iter()
            .find(|m| m.name == "insolation_ratio" && m.ts == start)
            .expect("the day with the gap is judged");
        assert!((ratio.value - 1.0).abs() < 0.05, "{}", ratio.value);
        let cover = out
            .metrics
            .iter()
            .find(|m| m.name == "daylight_coverage" && m.ts == start)
            .expect("coverage of the day");
        assert!((0.8..0.9).contains(&cover.value), "{}", cover.value);
    }

    #[test]
    fn a_missing_day_has_zero_coverage_also_in_a_record_of_many_years() {
        // 28 years between two days of data exceed 10,000 days: every day in between has no
        // sample and still gets its daylight_coverage of 0.
        let far: i64 = 10_227;
        let shift = far * 86_400 * NS_PER_SEC;
        let mut ts: Vec<i64> = (0..PER_DAY as i64).map(|k| T0 + k * STEP).collect();
        let mut values: Vec<f64> = ts.iter().map(|&t| sky(t, LAT, LON, 0.15).0).collect();
        ts.extend((0..PER_DAY as i64).map(|k| T0 + shift + k * STEP));
        values.extend((0..PER_DAY as i64).map(|k| sky(T0 + shift + k * STEP, LAT, LON, 0.15).0));
        let mut meta = SeriesMeta::new("ghi");
        meta.unit = Some("W/m2".into());
        (meta.latitude, meta.longitude) = (Some(LAT), Some(LON));
        let f = SeriesFrame::with_default_quality(meta, ts, values).unwrap();
        let out = run(&f);
        let cover = metric_values(&out, "daylight_coverage");
        assert!(cover.len() > 10_000, "{}", cover.len());
        assert!(cover.iter().all(|c| (0.0..=1.0).contains(c)));
        let mid = solar::solar_day_start(solar::solar_day(T0, LON) + far / 2, LON);
        let m = out
            .metrics
            .iter()
            .find(|m| m.name == "daylight_coverage" && m.ts == mid)
            .expect("coverage of a missing day in the gap");
        assert_eq!(m.value, 0.0);
    }

    #[test]
    fn two_one_second_bursts_far_apart_do_not_integrate_the_days_between() {
        // Two ten-minute bursts 2,000 days apart under a one-second declared interval: the
        // empty days in between are not integrated over their day-long grid.
        let mut ts: Vec<i64> = (0..600).map(|i| T0 + i * NS_PER_SEC).collect();
        let later = T0 + 2_000i64 * 86_400 * NS_PER_SEC;
        ts.extend((0..600).map(|i| later + i * NS_PER_SEC));
        let values = vec![500.0; ts.len()];
        let mut meta = SeriesMeta::new("ghi");
        meta.unit = Some("W/m2".into());
        (meta.latitude, meta.longitude) = (Some(LAT), Some(LON));
        meta.expected_interval_ns = Some(NS_PER_SEC);
        let f = SeriesFrame::with_default_quality(meta, ts, values).unwrap();
        let began = std::time::Instant::now();
        let out = run(&f);
        let took = began.elapsed();
        assert!(took.as_secs() < 20, "took {took:?}");
        let cover = metric_values(&out, "daylight_coverage");
        assert!(cover.len() >= 2_000, "{}", cover.len());
        assert!(cover.iter().filter(|c| **c == 0.0).count() >= 1_998);
    }

    #[test]
    fn coverage_counts_the_expected_positions_a_day_actually_has() {
        // An hourly declared interval with one-minute samples in two daylight hours: the
        // samples fill two of the day's expected positions, not the whole day.
        let day = solar::solar_day(T0 + 60 * STEP, LON);
        let start = solar::solar_day_start(day, LON);
        let daylight: Vec<i64> = (0..24)
            .filter(|&h| solar::position(start + h * NS_PER_HOUR, LAT, LON).zenith_deg < 90.0)
            .collect();
        let expected = daylight.len();
        assert!(expected >= 8, "June at Munich: {expected}");
        let hours = [daylight[3], daylight[4]];
        let ts: Vec<i64> = hours
            .iter()
            .flat_map(|&h| (0..60).map(move |m| start + h * NS_PER_HOUR + m * NS_PER_MIN))
            .collect();
        let values = vec![0.0; ts.len()];
        let mut meta = SeriesMeta::new("ghi");
        meta.unit = Some("W/m2".into());
        (meta.latitude, meta.longitude) = (Some(LAT), Some(LON));
        meta.expected_interval_ns = Some(NS_PER_HOUR);
        let f = SeriesFrame::with_default_quality(meta.clone(), ts, values).unwrap();
        let out = run(&f);
        let cover = out
            .metrics
            .iter()
            .find(|m| m.name == "daylight_coverage" && m.ts == start)
            .expect("coverage of the day");
        assert!((cover.value - 2.0 / expected as f64).abs() < 1e-9, "{}", cover.value);
        assert!(cover.value < 0.8);
        assert!(out.findings.is_empty(), "{:?}", out.findings);
        assert!(metric_values(&out, "insolation_ratio").is_empty());
        // A half-hour series over a whole day still covers it: no finer sample is counted twice.
        let half: Vec<i64> = (0..24 * 2).map(|i| start + i * 30 * NS_PER_MIN).collect();
        let half_values = vec![100.0; half.len()];
        let f = SeriesFrame::with_default_quality(meta.clone(), half, half_values).unwrap();
        let out = run(&f);
        let cover = out
            .metrics
            .iter()
            .find(|m| m.name == "daylight_coverage" && m.ts == start)
            .expect("coverage of the day");
        assert!((cover.value - 1.0).abs() < 1e-9, "{}", cover.value);
    }

    #[test]
    fn bad_params_are_invalid() {
        let f = site();
        let ctx = CheckContext::from_frame(&f);
        for (params, message) in [
            (serde_json::json!({"csi_max": 0}), "csi_max must be"),
            (serde_json::json!({"zenith_max": 120}), "zenith_max must be"),
            (serde_json::json!({"insolation_min": -1}), "insolation_min must be"),
            (serde_json::json!({"insolation_min": 1.4, "insolation_max": 1.2}), "insolation_max must be"),
            (serde_json::json!({"min_coverage": 0}), "min_coverage must be"),
            (serde_json::json!({"min_coverage": 1.2}), "min_coverage must be"),
            (serde_json::json!({"min_duration": "soon"}), "cannot parse duration"),
        ] {
            let check: ClearSky = serde_json::from_value(params).unwrap();
            let err = check.run(&f, &ctx).unwrap_err();
            assert!(matches!(err, Error::InvalidParams { .. }) && err.to_string().contains(message), "{err}");
        }
        assert!(crate::Registry::build(ID, &serde_json::json!({"csi_max": 0})).is_err());
    }

    #[test]
    fn the_registry_runs_the_check_under_its_id() {
        let info = crate::Registry::catalogue().into_iter().find(|c| c.id == ID).expect("in catalogue");
        assert_eq!(info.scope, crate::registry::CheckScope::Series);
        let configs =
            vec![crate::CheckConfig { id: ID.into(), params: serde_json::Value::Null, enabled: true }];
        let f = site();
        let out = crate::Registry::run(&configs, &f, &CheckContext::from_frame(&f)).unwrap();
        assert!(out.findings.is_empty());
        assert!(out.skipped.is_empty());
    }
}
