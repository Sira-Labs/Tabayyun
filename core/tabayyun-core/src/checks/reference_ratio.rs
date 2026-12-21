//! `energy.pv.reference_ratio` — a plant's irradiance sensor against a reference: soiling
//! loss and pyranometer drift (catalogue #35, spec 067).
//!
//! A `reference` group names the plant's own irradiance sensor (role `plant`) and a
//! reference measurement of the same quantity (role `reference`). Both members are aligned
//! on the common grid of spec 008; a bin counts as a pair when both sides are finite, the
//! reference is at least `min_irradiance` and the plant value is above 0. Per solar day of
//! the site (UTC days without a location) the daily ratio is the sum of the plant values
//! over the sum of the reference values of the day's pairs; a day with at least `min_pairs`
//! pairs is judged.
//!
//! - **Cleaning.** A judged day whose ratio is at least `recovery_gain` above the previous
//!   judged day opens a new cycle; the clean level of a cycle is the largest daily ratio of
//!   the cycle so far.
//! - `soiling`: a judged day at or below `clean_level × (1 − soiling_loss)`. A run of
//!   flagged judged days is an episode; one of at least `min_days` judged days is a finding.
//! - `pyranometer_drift`: over all judged days of the window, when there are at least
//!   `drift_min_days` of them, no day opened a new cycle (the change never recovered) and no
//!   `soiling` episode was reported, the Theil–Sen slope of the daily ratio over time gives
//!   the change over the window; at least `drift_change` is a finding.
//!
//! Findings go to the `plant` series; a `ratio` metric is written for every judged day.

use super::irradiance_limits::is_irradiance_unit;
use super::level_drift::theil_sen;
use super::{metric, CheckContext, CheckOutput};
use crate::align::align;
use crate::cross::{
    in_group, member_name as name, member_with_role, num, with_group_params, CrossCheck, GroupKind,
    MemberRole, SeriesGroup,
};
use crate::error::{Error, Result};
use crate::finding::{Dimension, Finding, Severity, Window};
use crate::frame::{IrradianceComponent, SeriesFrame};
use crate::solar;
use crate::time::{format_utc, NS_PER_DAY};
use serde::{Deserialize, Serialize};

pub const ID: &str = "energy.pv.reference_ratio";

#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(default)]
pub struct ReferenceRatio {
    /// W/m²; the reference of a pair must be at least this (and above 0); the plant value
    /// must be above 0.
    pub min_irradiance: f64,
    /// Usable pairs a judged solar day needs.
    pub min_pairs: usize,
    /// Relative loss below the clean level that flags a day.
    pub soiling_loss: f64,
    /// Rise of the daily ratio over the previous judged day that opens a new cycle.
    pub recovery_gain: f64,
    /// Judged days a soiling episode needs.
    pub min_days: usize,
    /// Absolute change of the daily ratio over the window that counts as drift, in ratio
    /// points (0.02 = 2 % of the ratio).
    pub drift_change: f64,
    /// Judged days the drift rule needs.
    pub drift_min_days: usize,
    pub severity: Severity,
}

impl Default for ReferenceRatio {
    fn default() -> Self {
        Self {
            min_irradiance: 100.0,
            min_pairs: 6,
            soiling_loss: 0.03,
            recovery_gain: 0.01,
            min_days: 7,
            drift_change: 0.02,
            drift_min_days: 28,
            severity: Severity::Medium,
        }
    }
}

/// A judged solar day: its number, its start and its daily ratio.
#[derive(Debug, Clone, Copy)]
struct Day {
    start: i64,
    ratio: f64,
}

fn component_word(c: IrradianceComponent) -> &'static str {
    match c {
        IrradianceComponent::Ghi => "ghi",
        IrradianceComponent::Dni => "dni",
        IrradianceComponent::Dhi => "dhi",
        IrradianceComponent::Poa => "poa",
    }
}

impl ReferenceRatio {
    /// The parameters the check refuses whatever the group; `run` calls it again on the
    /// check's params with the group's on top.
    pub(crate) fn validate(&self) -> Result<()> {
        let invalid = |reason: &str| Error::InvalidParams { check: ID.into(), reason: reason.into() };
        if !(self.min_irradiance.is_finite() && self.min_irradiance >= 0.0) {
            return Err(invalid("min_irradiance must be a number of 0 or more"));
        }
        if self.min_pairs < 1 {
            return Err(invalid("min_pairs must be at least 1"));
        }
        for (key, v) in [("soiling_loss", self.soiling_loss), ("drift_change", self.drift_change)] {
            if !(v.is_finite() && v > 0.0 && v <= 1.0) {
                return Err(invalid(&format!("{key} must be a number above 0 and at most 1")));
            }
        }
        if !(self.recovery_gain.is_finite() && self.recovery_gain > 0.0) {
            return Err(invalid("recovery_gain must be a number above 0"));
        }
        if self.min_days < 2 {
            return Err(invalid("min_days must be at least 2"));
        }
        if self.drift_min_days < 2 {
            return Err(invalid("drift_min_days must be at least 2"));
        }
        Ok(())
    }
}

impl CrossCheck for ReferenceRatio {
    fn id(&self) -> &'static str {
        ID
    }
    fn dimension(&self) -> Dimension {
        Dimension::Consistency
    }
    fn default_severity(&self) -> Severity {
        self.severity
    }
    fn kinds(&self) -> &'static [GroupKind] {
        &[GroupKind::Reference]
    }

    fn run(&self, frames: &[&SeriesFrame], group: &SeriesGroup, ctx: &CheckContext) -> Result<CheckOutput> {
        let p = with_group_params(self, ID, group)?;
        p.validate().map_err(in_group(group))?;
        let mut out = CheckOutput::default();
        let Some(plant) = member_with_role(frames, group, MemberRole::Plant) else {
            return Ok(out);
        };
        let Some(reference) = member_with_role(frames, group, MemberRole::Reference) else {
            return Ok(out);
        };
        for member in [plant, reference] {
            let unit = member.meta.unit.as_deref().map(str::trim).filter(|u| !u.is_empty());
            if !is_irradiance_unit(unit) {
                let reason = match unit {
                    Some(unit) => format!("{} is in {unit}, not W/m²", name(member)),
                    None => format!("{} has no unit, not W/m²", name(member)),
                };
                out.skipped.push((ID.into(), reason));
                return Ok(out);
            }
        }
        if plant.meta.irradiance_component.is_some()
            && reference.meta.irradiance_component.is_some()
            && plant.meta.irradiance_component != reference.meta.irradiance_component
        {
            let a = plant.meta.irradiance_component.unwrap_or(IrradianceComponent::Ghi);
            let b = reference.meta.irradiance_component.unwrap_or(IrradianceComponent::Ghi);
            out.skipped.push((
                ID.into(),
                format!("plant measures {}, reference {}", component_word(a), component_word(b)),
            ));
            return Ok(out);
        }
        let location = plant.meta.location().or_else(|| reference.meta.location());
        let day_of = |ts: i64| -> i64 {
            match location {
                Some((_, lon)) => solar::solar_day(ts, lon),
                None => ts.div_euclid(NS_PER_DAY),
            }
        };
        let day_start = |day: i64| -> i64 {
            match location {
                Some((_, lon)) => solar::solar_day_start(day, lon),
                None => day.saturating_mul(NS_PER_DAY),
            }
        };
        // Normalised first: a sample repeated at one timestamp counts once in its bin's mean.
        let (plant_n, reference_n) = (plant.normalized().0, reference.normalized().0);
        let aligned = align(&[&plant_n, &reference_n], None);
        if aligned.grid_ns <= 0 {
            return Ok(out);
        }

        // Daily sums of the pairs, one entry per solar day with at least one pair.
        let mut sums: Vec<(i64, f64, f64, usize)> = Vec::new(); // (day, plant, reference, pairs)
        for i in 0..aligned.len() {
            let (pv, rv) = (aligned.columns[0][i], aligned.columns[1][i]);
            if !(pv.is_finite() && rv.is_finite() && rv >= p.min_irradiance && rv > 0.0 && pv > 0.0) {
                continue;
            }
            let day = day_of(aligned.ts[i]);
            match sums.last_mut() {
                Some(last) if last.0 == day => {
                    last.1 += pv;
                    last.2 += rv;
                    last.3 += 1;
                }
                _ => sums.push((day, pv, rv, 1)),
            }
        }
        let judged: Vec<Day> = sums
            .iter()
            .filter(|s| s.3 >= p.min_pairs && s.2 > 0.0 && (s.1 / s.2).is_finite())
            .map(|&(number, sum_p, sum_r, _)| Day { start: day_start(number), ratio: sum_p / sum_r })
            .collect();
        if judged.is_empty() {
            return Ok(out);
        }
        for d in &judged {
            out.metrics.push(metric(ID, plant, "ratio", d.start, d.ratio));
        }

        // Cleanings, clean levels and flagged days.
        let mut clean = f64::NAN;
        let mut cleaning = false;
        let mut prev: Option<f64> = None;
        let mut clean_at: Vec<f64> = Vec::with_capacity(judged.len());
        let mut flagged: Vec<bool> = Vec::with_capacity(judged.len());
        for (i, d) in judged.iter().enumerate() {
            let opens = match prev {
                Some(q) => d.ratio - q >= p.recovery_gain,
                None => true,
            };
            if opens {
                if i > 0 {
                    cleaning = true;
                }
                clean = d.ratio;
            } else {
                clean = clean.max(d.ratio);
            }
            clean_at.push(clean);
            flagged.push(d.ratio <= clean * (1.0 - p.soiling_loss));
            prev = Some(d.ratio);
        }

        // Rule `soiling`: runs of flagged judged days.
        let mut episodes: Vec<(usize, usize)> = Vec::new();
        let mut i = 0;
        while i < flagged.len() {
            if !flagged[i] {
                i += 1;
                continue;
            }
            let s = i;
            while i + 1 < flagged.len() && flagged[i + 1] {
                i += 1;
            }
            if i + 1 - s >= p.min_days {
                episodes.push((s, i + 1));
            }
            i += 1;
        }
        for &(s, e) in &episodes {
            let worst = (s..e).min_by(|&a, &b| judged[a].ratio.total_cmp(&judged[b].ratio)).unwrap_or(s);
            let w = Window::new(judged[s].start, judged[e - 1].start.saturating_add(NS_PER_DAY));
            let clean_ratio = clean_at[worst];
            let loss_pct = (clean_ratio - judged[worst].ratio) / clean_ratio * 100.0;
            let mut evidence = group.evidence_base();
            evidence.extend(
                serde_json::json!({
                    "rule": "soiling", "days": e - s, "clean_ratio": clean_ratio,
                    "worst_ratio": judged[worst].ratio, "worst_day": judged[worst].start,
                    "loss_pct": loss_pct, "limit_pct": p.soiling_loss * 100.0,
                    "from": w.start, "to": w.end,
                })
                .as_object()
                .cloned()
                .unwrap_or_default(),
            );
            let summary = format!(
                "{} reads {} % below its clean ratio against {} for {} judged days from {}: \
                 {} against the clean level {} (allowed loss {} %)",
                name(plant),
                num(loss_pct),
                name(reference),
                e - s,
                format_utc(w.start),
                num(judged[worst].ratio),
                num(clean_ratio),
                num(p.soiling_loss * 100.0),
            );
            out.findings.push(Finding::new(
                ID,
                &plant.meta.id,
                Dimension::Consistency,
                p.severity,
                w,
                ctx.window.overlap_fraction(&w),
                summary,
                serde_json::Value::Object(evidence),
            ));
        }

        // Rule `pyranometer_drift`: a monotone change that never recovered.
        if judged.len() >= p.drift_min_days && !cleaning && episodes.is_empty() {
            let xs: Vec<f64> = judged
                .iter()
                .map(|d| (d.start.saturating_sub(judged[0].start) as f64) / NS_PER_DAY as f64)
                .collect();
            let ys: Vec<f64> = judged.iter().map(|d| d.ratio).collect();
            if let Some(slope) = theil_sen(&xs, &ys) {
                let span = xs[xs.len() - 1] - xs[0];
                let change = slope * span;
                if change.abs() >= p.drift_change {
                    let w = Window::new(
                        judged[0].start,
                        judged[judged.len() - 1].start.saturating_add(NS_PER_DAY),
                    );
                    let mut evidence = group.evidence_base();
                    evidence.extend(
                        serde_json::json!({
                            "rule": "pyranometer_drift", "days": judged.len(),
                            "slope_per_day": slope, "change_pct": change * 100.0,
                            "first_ratio": judged[0].ratio, "last_ratio": judged[judged.len() - 1].ratio,
                            "limit_pct": p.drift_change * 100.0, "from": w.start, "to": w.end,
                        })
                        .as_object()
                        .cloned()
                        .unwrap_or_default(),
                    );
                    let summary = format!(
                        "{} drifts {} {} % against {} over {} judged days from {}: the daily ratio \
                         goes from {} to {} (allowed change {} %)",
                        name(plant),
                        if change < 0.0 { "down by" } else { "up by" },
                        num(change.abs() * 100.0),
                        name(reference),
                        judged.len(),
                        format_utc(w.start),
                        num(judged[0].ratio),
                        num(judged[judged.len() - 1].ratio),
                        num(p.drift_change * 100.0),
                    );
                    out.findings.push(Finding::new(
                        ID,
                        &plant.meta.id,
                        Dimension::Consistency,
                        p.severity,
                        w,
                        ctx.window.overlap_fraction(&w),
                        summary,
                        serde_json::Value::Object(evidence),
                    ));
                }
            }
        }
        out.findings.sort_by_key(|f| f.window.start);
        Ok(out)
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::cross::GroupMember;
    use crate::frame::SeriesMeta;
    use crate::registry::Registry;
    use crate::time::{NS_PER_MIN, NS_PER_SEC};

    const T0: i64 = 1_718_841_600 * NS_PER_SEC; // 2024-06-20T00:00Z
    const STEP: i64 = 15 * NS_PER_MIN;
    const DAYS: usize = 42;
    const PER_DAY: i64 = 86_400_000_000_000 / STEP;
    const LAT: f64 = 48.137;

    /// A daylight curve in W/m²: a half sine between 06:00 and 18:00 UTC, 0 at night.
    fn curve(ts: i64) -> f64 {
        let frac = ts.rem_euclid(86_400_000_000_000) as f64 / 86_400_000_000_000.0;
        if !(0.25..0.75).contains(&frac) {
            return 0.0;
        }
        1000.0 * (std::f64::consts::PI * (frac - 0.25) / 0.5).sin()
    }

    /// `days` of 15-minute reference and plant series; `gain(day)` scales the plant.
    fn pair(days: usize, gain: impl Fn(usize) -> f64) -> [SeriesFrame; 2] {
        let n = days as i64 * PER_DAY;
        let ts: Vec<i64> = (0..n).map(|i| T0 + i * STEP).collect();
        let reference: Vec<f64> = ts.iter().map(|&t| curve(t)).collect();
        let plant: Vec<f64> =
            ts.iter().enumerate().map(|(i, &t)| curve(t) * gain(i / PER_DAY as usize)).collect();
        let frame = |id: &str, name: &str, values: Vec<f64>| {
            let mut meta = SeriesMeta::new(id);
            meta.name = Some(name.into());
            meta.unit = Some("W/m2".into());
            SeriesFrame::with_default_quality(meta, ts.clone(), values).unwrap()
        };
        [frame("plant", "Plant GHI", plant), frame("reference", "Reference GHI", reference)]
    }

    fn group(params: serde_json::Value) -> SeriesGroup {
        let member = |id: &str, role| GroupMember { series_id: id.into(), role };
        SeriesGroup {
            id: "g-ref".into(),
            name: "Plant reference".into(),
            kind: GroupKind::Reference,
            members: vec![member("plant", MemberRole::Plant), member("reference", MemberRole::Reference)],
            params,
        }
    }

    fn check(frames: &[SeriesFrame; 2], params: serde_json::Value) -> Result<CheckOutput> {
        let ctx = CheckContext::from_frame(&frames[0]);
        ReferenceRatio::default().run(&frames.iter().collect::<Vec<_>>(), &group(params), &ctx)
    }

    fn run(frames: &[SeriesFrame; 2]) -> CheckOutput {
        check(frames, serde_json::Value::Null).unwrap()
    }

    fn rules(out: &CheckOutput) -> Vec<&str> {
        out.findings.iter().map(|f| f.evidence["rule"].as_str().unwrap()).collect()
    }

    #[test]
    fn a_constant_ratio_gives_no_finding_and_a_ratio_metric() {
        let f = pair(DAYS, |_| 0.98);
        let out = run(&f);
        assert!(out.findings.is_empty(), "{:?}", out.findings);
        assert_eq!(out.metrics.len(), DAYS);
        assert!(out.metrics.iter().all(|m| m.name == "ratio" && (m.value - 0.98).abs() < 1e-9));
        assert_eq!(out.metrics[0].ts, T0);
        assert!(out.skipped.is_empty());
    }

    #[test]
    fn a_linear_drift_of_two_and_a_half_percent_over_forty_days_is_reported() {
        let f = pair(40, |d| 1.0 - 0.025 * d as f64 / 39.0);
        let out = run(&f);
        assert_eq!(rules(&out), vec!["pyranometer_drift"]);
        let ev = &out.findings[0].evidence;
        assert_eq!(ev["days"], 40);
        assert!((ev["change_pct"].as_f64().unwrap() + 2.5).abs() < 0.2, "{ev}");
        assert!((ev["limit_pct"].as_f64().unwrap() - 2.0).abs() < 1e-9);
        assert_eq!(out.findings[0].series_id, "plant");
        assert_eq!(out.findings[0].dimension, Dimension::Consistency);
        assert_eq!(ev["group_id"], "g-ref");
        let w = &out.findings[0].window;
        assert_eq!(w.start, T0);
        assert_eq!(w.end, T0 + 40 * 86_400_000_000_000);
    }

    #[test]
    fn a_change_below_the_drift_limit_is_not_reported() {
        let f = pair(40, |d| 1.0 - 0.01 * d as f64 / 39.0);
        assert!(run(&f).findings.is_empty());

        // 2.5 % over 20 judged days: below `drift_min_days` and below `soiling_loss`.
        let f = pair(20, |d| 1.0 - 0.025 * d as f64 / 19.0);
        assert!(run(&f).findings.is_empty());
    }

    #[test]
    fn a_soiling_episode_and_its_cleaning_are_reported_as_soiling_not_drift() {
        let f = pair(40, |d| if (5..15).contains(&d) { 0.95 } else { 1.0 });
        let out = run(&f);
        assert_eq!(rules(&out), vec!["soiling"]);
        let ev = &out.findings[0].evidence;
        assert_eq!(ev["days"], 10);
        assert_eq!(ev["worst_day"], T0 + 5 * 86_400_000_000_000);
        assert!((ev["worst_ratio"].as_f64().unwrap() - 0.95).abs() < 1e-9);
        assert!((ev["clean_ratio"].as_f64().unwrap() - 1.0).abs() < 1e-9);
        assert!((ev["loss_pct"].as_f64().unwrap() - 5.0).abs() < 1e-6);
        assert!((ev["limit_pct"].as_f64().unwrap() - 3.0).abs() < 1e-9);
        let w = &out.findings[0].window;
        assert_eq!(w.start, T0 + 5 * 86_400_000_000_000);
        assert_eq!(w.end, T0 + 15 * 86_400_000_000_000);
    }

    #[test]
    fn a_small_or_short_loss_is_not_reported() {
        // A gradual 1.5 % decline over 40 days is below `drift_change` and `soiling_loss`.
        let f = pair(40, |d| 1.0 - 0.015 * d as f64 / 39.0);
        assert!(run(&f).findings.is_empty());

        // A 2 % step that never recovers is below `soiling_loss` and not a trend, so it is
        // not drift either.
        let f = pair(40, |d| if d >= 5 { 0.98 } else { 1.0 });
        assert!(run(&f).findings.is_empty());

        // A 5 % loss over 5 judged days: shorter than `min_days`; the cleaning at day 10
        // ends the window's monotone change, so no drift either.
        let f = pair(40, |d| if (5..10).contains(&d) { 0.95 } else { 1.0 });
        assert!(run(&f).findings.is_empty());
    }

    #[test]
    fn a_day_without_enough_pairs_has_no_ratio_and_does_not_break_a_soiling_run() {
        let mut f = pair(40, |d| if (5..15).contains(&d) { 0.95 } else { 1.0 });
        // Day 8: only two pairs of the day hold a value (half an hour after sunrise).
        let day8 = T0 + 8 * 86_400_000_000_000;
        for frame in &mut f {
            for i in 0..frame.ts.len() {
                let t = frame.ts[i];
                let in_day = (day8..day8 + 86_400_000_000_000).contains(&t);
                let kept = t >= day8 + 6 * 3_600_000_000_000
                    && t < day8 + 6 * 3_600_000_000_000 + 45 * 60_000_000_000;
                if in_day && !kept {
                    frame.values[i] = f64::NAN;
                }
            }
        }
        let out = run(&f);
        assert_eq!(rules(&out), vec!["soiling"]);
        assert_eq!(out.findings[0].evidence["days"], 9);
        assert!(out.metrics.iter().all(|m| m.ts != day8), "day 8 has no ratio");
        assert_eq!(out.metrics.len(), 39);
    }

    #[test]
    fn members_with_different_intervals_align_on_the_coarser_one() {
        // Reference hourly (the mean of the four 15-minute curves of the hour), plant every
        // 15 minutes at 98 % of it: on the hourly grid the ratio is exactly 0.98.
        let days = 5usize;
        let n = days as i64 * PER_DAY;
        let ts15: Vec<i64> = (0..n).map(|i| T0 + i * STEP).collect();
        let ts60: Vec<i64> = (0..n / 4).map(|i| T0 + i * 4 * STEP).collect();
        let reference: Vec<f64> =
            ts60.iter().map(|&t| (0..4).map(|k| curve(t + k * STEP)).sum::<f64>() / 4.0).collect();
        let plant: Vec<f64> = ts15.iter().map(|&t| curve(t) * 0.98).collect();
        let frame = |id: &str, unit_step: i64, ts: Vec<i64>, values: Vec<f64>| {
            let mut meta = SeriesMeta::new(id);
            meta.unit = Some("W/m2".into());
            meta.expected_interval_ns = Some(unit_step);
            SeriesFrame::with_default_quality(meta, ts, values).unwrap()
        };
        let frames = [frame("plant", STEP, ts15, plant), frame("reference", 4 * STEP, ts60, reference)];
        let out = run(&frames);
        assert!(out.findings.is_empty(), "{:?}", out.findings);
        assert_eq!(out.metrics.len(), days);
        assert!(out.metrics.iter().all(|m| (m.value - 0.98).abs() < 1e-9));
    }

    #[test]
    fn units_and_components_are_checked_before_any_day_is_built() {
        let mut f = pair(10, |_| 0.98);
        f[1].meta.unit = Some("kW/m2".into());
        let out = run(&f);
        assert!(out.findings.is_empty() && out.metrics.is_empty());
        assert_eq!(out.skipped.len(), 1);
        assert!(out.skipped[0].1.contains("Reference GHI is in kW/m2, not W/m²"), "{:?}", out.skipped);

        let mut f = pair(10, |_| 0.98);
        f[0].meta.irradiance_component = Some(IrradianceComponent::Ghi);
        f[1].meta.irradiance_component = Some(IrradianceComponent::Poa);
        let out = run(&f);
        assert_eq!(out.skipped[0].1, "plant measures ghi, reference poa");

        let mut f = pair(10, |_| 0.98);
        f[0].meta.irradiance_component = Some(IrradianceComponent::Ghi);
        f[1].meta.irradiance_component = Some(IrradianceComponent::Ghi);
        assert!(run(&f).skipped.is_empty());
        f[1].meta.irradiance_component = None;
        assert!(run(&f).skipped.is_empty());
    }

    #[test]
    fn solar_days_follow_the_location() {
        // The same local curve at 150°E and at 0°: the gains are per solar day, so the
        // judged days and ratios match although the UTC days they cover differ.
        let days = 14usize;
        let build = |lon: f64| -> [SeriesFrame; 2] {
            let n = (days as i64 + 1) * PER_DAY;
            let ts: Vec<i64> = (0..n).map(|i| T0 + i * STEP).collect();
            let local = |t: i64| t + solar::longitude_offset_ns(lon);
            let gain = |t: i64| {
                let d =
                    solar::solar_day(t, lon) - solar::solar_day(T0 + solar::longitude_offset_ns(lon), lon);
                if (2..11).contains(&d) {
                    0.95
                } else {
                    1.0
                }
            };
            let reference: Vec<f64> = ts.iter().map(|&t| curve(local(t))).collect();
            let plant: Vec<f64> = ts.iter().map(|&t| curve(local(t)) * gain(t)).collect();
            let frame = |id: &str, values: Vec<f64>| {
                let mut meta = SeriesMeta::new(id);
                meta.unit = Some("W/m2".into());
                (meta.latitude, meta.longitude) = (Some(LAT), Some(lon));
                SeriesFrame::with_default_quality(meta, ts.clone(), values).unwrap()
            };
            [frame("plant", plant), frame("reference", reference)]
        };
        let a = run(&build(0.0));
        let b = run(&build(150.0));
        assert_eq!(rules(&a), vec!["soiling"]);
        assert_eq!(rules(&b), vec!["soiling"]);
        assert_eq!(a.findings[0].evidence["days"], 9);
        assert_eq!(b.findings[0].evidence["days"], 9);
        assert!((a.findings[0].evidence["loss_pct"].as_f64().unwrap() - 5.0).abs() < 1e-6);
        assert!((b.findings[0].evidence["loss_pct"].as_f64().unwrap() - 5.0).abs() < 1e-6);
        let starts = |out: &CheckOutput| out.metrics.iter().filter(|m| m.value < 0.96).count();
        assert_eq!(starts(&a), 9);
        assert_eq!(starts(&b), 9);
        assert!(a.metrics.iter().all(|m| b.metrics.iter().all(|n| n.ts != m.ts)));
    }

    #[test]
    fn a_zero_reference_and_an_overflowing_ratio_are_dropped() {
        // A reference of 0 is not a pair even when `min_irradiance` is 0: the ratio of the
        // day stays finite (the plant's daylight values against the reference's daylight).
        let mut f = pair(10, |_| 0.98);
        for i in 0..f[0].ts.len() {
            if curve(f[1].ts[i]) == 0.0 {
                f[0].values[i] = 1.0;
            }
        }
        let out = check(&f, serde_json::json!({"min_irradiance": 0.0})).unwrap();
        assert!(out.findings.is_empty(), "{:?}", out.findings);
        assert_eq!(out.metrics.len(), 10);
        assert!(out.metrics.iter().all(|m| (m.value - 0.98).abs() < 1e-9));

        // Samples near `f64::MAX` overflow the daily sums: the ratio is not finite and the
        // day is dropped (no metric, no finding, no panic in the drift rule).
        let f = pair(40, |_| 1.0);
        let huge = [
            {
                let mut g = f[0].clone();
                g.values.iter_mut().for_each(|v| *v = f64::MAX);
                g
            },
            {
                let mut g = f[1].clone();
                g.values.iter_mut().for_each(|v| *v = f64::MAX);
                g
            },
        ];
        let out = run(&huge);
        assert!(out.findings.is_empty() && out.metrics.is_empty(), "{:?}", out.findings);
    }

    #[test]
    fn bad_params_are_invalid() {
        let frames = pair(5, |_| 0.98);
        let bad = |params: serde_json::Value| {
            let ctx = CheckContext::from_frame(&frames[0]);
            ReferenceRatio::default()
                .run(&frames.iter().collect::<Vec<_>>(), &group(params), &ctx)
                .unwrap_err()
        };
        for (key, value) in [
            ("min_irradiance", serde_json::json!(-1.0)),
            ("min_pairs", serde_json::json!(0)),
            ("soiling_loss", serde_json::json!(0.0)),
            ("soiling_loss", serde_json::json!(1.5)),
            ("recovery_gain", serde_json::json!(0.0)),
            ("drift_change", serde_json::json!(-0.1)),
            ("min_days", serde_json::json!(1)),
            ("drift_min_days", serde_json::json!(1)),
        ] {
            let err = bad(serde_json::json!({ key: value }));
            assert!(err.to_string().contains(key), "{key}: {err}");
            assert!(err.to_string().contains("group g-ref"), "{err}");
        }
        // The registry refuses a bad parameter when the check is built.
        let err = Registry::build_cross(ID, &serde_json::json!({"min_pairs": 0})).err().unwrap();
        assert!(err.to_string().contains("min_pairs"));
        // The defaults are the catalogue's.
        let defaults = Registry::defaults(ID).unwrap();
        assert_eq!(defaults["min_irradiance"], 100.0);
        assert_eq!(defaults["soiling_loss"], 0.03);
        assert_eq!(defaults["drift_min_days"], 28);
    }
}
