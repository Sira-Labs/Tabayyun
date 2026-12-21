//! `energy.pv.performance_trend` — a declining daily performance ratio of a PV plant over
//! the judged days of the window (catalogue #37, spec 070).
//!
//! The group, its units, the `ac_capacity` check and the judged solar days are those of
//! check 36 (`performance_ratio::judged_days`): a `reference` group with an optional `power`
//! member in a unit of power and `ac_capacity` in its metadata. Per solar day the daily
//! performance ratio is `PR_d = 1000 × E / (ac_capacity × H_p)` over the pairs; a day with
//! fewer than `min_pairs` pairs or a gap share above `max_gap` is not judged.
//!
//! Rule `declining_pr`: over all judged days of the window, when there are at least
//! `min_days` of them, the Theil–Sen slope of the daily PR against the day offset since the
//! first judged day gives the fitted fall `drop = −slope × span`. At least `max_drop` is
//! one finding on the `power` series. A constant or rising PR is no finding, and a single
//! bad day among a flat run does not move the median slope.
//!
//! No metric is written: the daily PR is check 36's `pr` metric on the same power series.

use super::level_drift::theil_sen;
use super::performance_ratio::judged_days;
use super::{CheckContext, CheckOutput};
use crate::cross::{
    in_group, member_name as name, num, with_group_params, CrossCheck, GroupKind, SeriesGroup,
};
use crate::error::{Error, Result};
use crate::finding::{Dimension, Finding, Severity, Window};
use crate::frame::SeriesFrame;
use crate::time::{format_utc, NS_PER_DAY};
use serde::{Deserialize, Serialize};

pub const ID: &str = "energy.pv.performance_trend";

#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(default)]
pub struct PerformanceTrend {
    /// W/m²; a reference bin must be at least this (and above 0) to count.
    pub min_irradiance: f64,
    /// Pairs a judged solar day needs.
    pub min_pairs: usize,
    /// Largest unpaired share of the day's reference insolation a judged day may have.
    pub max_gap: f64,
    /// Fitted drop of the PR over the judged span at or above which the window is flagged.
    pub max_drop: f64,
    /// Judged days the trend rule needs.
    pub min_days: usize,
    pub severity: Severity,
}

impl Default for PerformanceTrend {
    fn default() -> Self {
        Self {
            min_irradiance: 100.0,
            min_pairs: 6,
            max_gap: 0.10,
            max_drop: 0.05,
            min_days: 14,
            severity: Severity::Medium,
        }
    }
}

impl PerformanceTrend {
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
        if !(self.max_gap.is_finite() && self.max_gap > 0.0 && self.max_gap <= 1.0) {
            return Err(invalid("max_gap must be a number above 0 and at most 1"));
        }
        if !(self.max_drop.is_finite() && self.max_drop > 0.0 && self.max_drop <= 1.0) {
            return Err(invalid("max_drop must be a number above 0 and at most 1"));
        }
        if self.min_days < 2 {
            return Err(invalid("min_days must be at least 2"));
        }
        Ok(())
    }
}

impl CrossCheck for PerformanceTrend {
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
        let Some(days) = judged_days(ID, frames, group, p.min_irradiance, p.min_pairs, p.max_gap, &mut out)?
        else {
            return Ok(out);
        };
        let judged = days.days;
        if judged.len() < p.min_days || judged.len() < 2 {
            return Ok(out);
        }
        // The x axis is the day offset since the first judged day, so a day that was not
        // judged leaves a gap in the axis and does not compress the slope. The offset is taken
        // in i128 so timestamps across the full range do not saturate.
        let xs: Vec<f64> = judged
            .iter()
            .map(|d| ((d.start as i128 - judged[0].start as i128) as f64) / NS_PER_DAY as f64)
            .collect();
        let ys: Vec<f64> = judged.iter().map(|d| d.pr).collect();
        let Some(slope) = theil_sen(&xs, &ys) else {
            return Ok(out);
        };
        let span = xs[xs.len() - 1] - xs[0];
        let drop = -slope * span;
        if !(drop.is_finite() && drop >= p.max_drop) {
            return Ok(out);
        }
        let first = judged[0];
        let last = judged[judged.len() - 1];
        let w = Window::new(first.start, last.start.saturating_add(NS_PER_DAY));
        let mut evidence = group.evidence_base();
        evidence.extend(
            serde_json::json!({
                "rule": "declining_pr", "days": judged.len(), "slope_per_day": slope,
                "drop": drop, "first_pr": first.pr, "last_pr": last.pr,
                "limit": p.max_drop, "from": w.start, "to": w.end,
            })
            .as_object()
            .cloned()
            .unwrap_or_default(),
        );
        let summary = format!(
            "{} falls by {} in performance ratio against {} over {} judged days from {}: {} and {} \
             at the ends (allowed drop {})",
            name(days.power),
            num(drop),
            days.reference_name,
            judged.len(),
            format_utc(w.start),
            num(first.pr),
            num(last.pr),
            num(p.max_drop),
        );
        out.findings.push(Finding::new(
            ID,
            &days.power.meta.id,
            Dimension::Consistency,
            p.severity,
            w,
            ctx.window.overlap_fraction(&w),
            summary,
            serde_json::Value::Object(evidence),
        ));
        Ok(out)
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::checks::performance_ratio::NO_POWER;
    use crate::cross::{GroupMember, MemberRole, SeriesGroup};
    use crate::frame::SeriesMeta;
    use crate::registry::Registry;
    use crate::time::NS_PER_MIN;

    const T0: i64 = 1_718_841_600 * 1_000_000_000; // 2024-06-20T00:00Z
    const STEP: i64 = 15 * NS_PER_MIN;
    const PER_DAY: i64 = 86_400_000_000_000 / STEP;
    const CAP: f64 = 100.0; // kW

    /// A daylight curve in W/m²: a half sine between 06:00 and 18:00 UTC, 0 at night.
    fn curve(ts: i64) -> f64 {
        let frac = ts.rem_euclid(86_400_000_000_000) as f64 / 86_400_000_000_000.0;
        if !(0.25..0.75).contains(&frac) {
            return 0.0;
        }
        1000.0 * (std::f64::consts::PI * (frac - 0.25) / 0.5).sin()
    }

    /// `days` of 15-minute plant and reference GHI at the curve, plant at 98 % of it, and
    /// the power at the curve × capacity × `pr(day)`.
    fn group_frames(
        days: usize,
        pr: impl Fn(usize) -> f64,
        keep: impl Fn(usize, usize) -> bool,
    ) -> ([SeriesFrame; 3], SeriesGroup) {
        let n = days as i64 * PER_DAY;
        let ts: Vec<i64> = (0..n).map(|i| T0 + i * STEP).collect();
        let reference: Vec<f64> = ts.iter().map(|&t| curve(t)).collect();
        let plant: Vec<f64> = reference.iter().map(|r| r * 0.98).collect();
        let power: Vec<f64> = ts
            .iter()
            .enumerate()
            .map(|(i, &t)| {
                if keep(i, i / PER_DAY as usize) {
                    curve(t) / 1000.0 * CAP * pr(i / PER_DAY as usize)
                } else {
                    f64::NAN
                }
            })
            .collect();
        let frame = |id: &str, name: &str, unit: &str, values: Vec<f64>| {
            let mut meta = SeriesMeta::new(id);
            meta.name = Some(name.into());
            meta.unit = Some(unit.into());
            SeriesFrame::with_default_quality(meta, ts.clone(), values).unwrap()
        };
        let mut power_frame = frame("power", "Plant power", "kW", power);
        power_frame.meta.ac_capacity = Some(CAP);
        let frames = [
            frame("plant", "Plant GHI", "W/m2", plant),
            frame("reference", "Reference GHI", "W/m2", reference),
            power_frame,
        ];
        let member = |id: &str, role| GroupMember { series_id: id.into(), role };
        let group = SeriesGroup {
            id: "g-ref".into(),
            name: "Plant reference".into(),
            kind: GroupKind::Reference,
            members: vec![
                member("plant", MemberRole::Plant),
                member("reference", MemberRole::Reference),
                member("power", MemberRole::Power),
            ],
            params: serde_json::Value::Null,
        };
        (frames, group)
    }

    fn check(
        frames: &[SeriesFrame; 3],
        group: &SeriesGroup,
        params: serde_json::Value,
    ) -> Result<CheckOutput> {
        let ctx = CheckContext::from_frame(&frames[0]);
        let g = SeriesGroup { params, ..group.clone() };
        PerformanceTrend::default().run(&frames.iter().collect::<Vec<_>>(), &g, &ctx)
    }

    fn run(frames: &[SeriesFrame; 3], group: &SeriesGroup) -> CheckOutput {
        check(frames, group, serde_json::Value::Null).unwrap()
    }

    #[test]
    fn a_falling_performance_ratio_is_one_finding() {
        // 30 days, PR falling linearly from 0.9 on day 0 to 0.7 on day 29.
        let (f, g) = group_frames(30, |d| 0.9 - 0.2 * d as f64 / 29.0, |_, _| true);
        let out = run(&f, &g);
        assert_eq!(out.findings.len(), 1, "{:?}", out.findings);
        let finding = &out.findings[0];
        assert_eq!(finding.series_id, "power");
        assert_eq!(finding.check_id, ID);
        assert_eq!(finding.dimension, Dimension::Consistency);
        assert_eq!(finding.severity, Severity::Medium);
        let w = &finding.window;
        assert_eq!(w.start, T0);
        assert_eq!(w.end, T0 + 30 * 86_400_000_000_000);
        let ev = &finding.evidence;
        assert_eq!(ev["rule"], "declining_pr");
        assert_eq!(ev["days"], 30);
        assert!((ev["drop"].as_f64().unwrap() - 0.2).abs() < 1e-9);
        assert!((ev["slope_per_day"].as_f64().unwrap() + 0.2 / 29.0).abs() < 1e-9);
        assert!((ev["first_pr"].as_f64().unwrap() - 0.9).abs() < 1e-9);
        assert!((ev["last_pr"].as_f64().unwrap() - 0.7).abs() < 1e-9);
        assert!((ev["limit"].as_f64().unwrap() - 0.05).abs() < 1e-9);
        assert_eq!(ev["group_id"], "g-ref");
        assert_eq!(ev["members"], serde_json::json!(["plant", "reference", "power"]));
        assert!(out.metrics.is_empty());
        assert!(out.skipped.is_empty());
    }

    #[test]
    fn a_mild_fall_or_a_rise_is_not_reported() {
        // 0.9 to 0.86: a drop of 0.04, under `max_drop` 0.05.
        let (f, g) = group_frames(30, |d| 0.9 - 0.04 * d as f64 / 29.0, |_, _| true);
        assert!(run(&f, &g).findings.is_empty());
        // A plant recovering from 0.6 to 0.8.
        let (f, g) = group_frames(30, |d| 0.6 + 0.2 * d as f64 / 29.0, |_, _| true);
        assert!(run(&f, &g).findings.is_empty());
        // Flat at 0.8.
        let (f, g) = group_frames(30, |_| 0.8, |_, _| true);
        assert!(run(&f, &g).findings.is_empty());
    }

    #[test]
    fn one_low_day_does_not_make_a_trend_and_min_days_is_enforced() {
        // One day at 0.5 among 30 flat days at 0.8: the Theil–Sen slope stays 0.
        let (f, g) = group_frames(30, |d| if d == 10 { 0.5 } else { 0.8 }, |_, _| true);
        assert!(run(&f, &g).findings.is_empty());
        // The same falling sequence with `min_days` above the 30 judged days.
        let (f, g) = group_frames(30, |d| 0.9 - 0.2 * d as f64 / 29.0, |_, _| true);
        let out = check(&f, &g, serde_json::json!({"min_days": 31})).unwrap();
        assert!(out.findings.is_empty());
        // A window with `min_days` 14 and 13 judged days: no finding.
        let (f, g) = group_frames(13, |d| 0.9 - 0.2 * d as f64 / 12.0, |_, _| true);
        assert!(run(&f, &g).findings.is_empty());
    }

    #[test]
    fn a_step_is_one_finding_over_the_whole_span() {
        // Fifteen days at 0.8, then fifteen at 0.6: the median pairwise slope declines.
        let (f, g) = group_frames(30, |d| if d < 15 { 0.8 } else { 0.6 }, |_, _| true);
        let out = run(&f, &g);
        assert_eq!(out.findings.len(), 1, "{:?}", out.findings);
        assert_eq!(out.findings[0].evidence["days"], 30);
        assert!(out.findings[0].evidence["drop"].as_f64().unwrap() >= 0.05);
    }

    #[test]
    fn days_with_a_large_gap_are_not_judged_and_keep_their_day_offset() {
        // A falling PR over 30 days; five days in the middle have a fifth of their insolation
        // unpaired (above `max_gap` 0.1), so they are not judged. The remaining 25 days keep
        // the 29-day span on the x axis: the fall is still 0.2.
        let (f, g) = group_frames(
            30,
            |d| 0.9 - 0.2 * d as f64 / 29.0,
            |i, d| {
                let bin = (i % PER_DAY as usize) as i64;
                let daylight = (24..72).contains(&bin);
                !((10..15).contains(&d) && daylight && bin % 5 == 0)
            },
        );
        let out = run(&f, &g);
        assert_eq!(out.findings.len(), 1, "{:?}", out.findings);
        assert_eq!(out.findings[0].evidence["days"], 25);
        assert!((out.findings[0].evidence["drop"].as_f64().unwrap() - 0.2).abs() < 1e-9);
    }

    #[test]
    fn units_members_and_capacity_are_checked_before_any_day_is_built() {
        let (f, g) = group_frames(20, |_| 0.8, |_, _| true);

        let mut bad_ref = f.clone();
        bad_ref[1].meta.unit = Some("kW/m2".into());
        let out = run(&bad_ref, &g);
        assert!(out.findings.is_empty());
        assert_eq!(out.skipped.len(), 1);
        assert!(out.skipped[0].1.contains("Reference GHI is in kW/m2, not W/m²"), "{:?}", out.skipped);

        let mut bad_power = f.clone();
        bad_power[2].meta.unit = Some("W/m2".into());
        let out = run(&bad_power, &g);
        assert_eq!(out.skipped[0].1, "Plant power is in W/m2, not a unit of power");

        let mut no_cap = f.clone();
        no_cap[2].meta.ac_capacity = None;
        let err = check(&no_cap, &g, serde_json::Value::Null).unwrap_err();
        assert!(matches!(err, Error::MissingMetadata { ref check, field: "ac_capacity" } if check == ID));

        // A reference group without a power member is skipped, named for this check.
        let (f, mut g2) = group_frames(10, |_| 0.8, |_, _| true);
        g2.members.pop();
        let ctx = CheckContext::from_frame(&f[0]);
        let out = PerformanceTrend::default().run(&f[..2].iter().collect::<Vec<_>>(), &g2, &ctx).unwrap();
        assert_eq!(out.skipped, vec![(ID.to_string(), NO_POWER.to_string())]);
        assert!(out.findings.is_empty());
    }

    #[test]
    fn members_with_different_intervals_align_on_the_coarser_one() {
        // Power hourly at the mean of its four quarters, PR falling from 0.9 to 0.7 over 5
        // days with `min_days` 3.
        let days = 5usize;
        let n = days as i64 * PER_DAY;
        let ts15: Vec<i64> = (0..n).map(|i| T0 + i * STEP).collect();
        let ts60: Vec<i64> = (0..n / 4).map(|i| T0 + i * 4 * STEP).collect();
        let reference: Vec<f64> = ts15.iter().map(|&t| curve(t)).collect();
        let power60: Vec<f64> = ts60
            .iter()
            .enumerate()
            .map(|(i, &t)| {
                let day = i / (PER_DAY as usize / 4);
                let pr = 0.9 - 0.2 * day as f64 / 4.0;
                (0..4).map(|k| curve(t + k * STEP)).sum::<f64>() / 4.0 / 1000.0 * CAP * pr
            })
            .collect();
        let frame = |id: &str, unit: &str, step: i64, ts: Vec<i64>, values: Vec<f64>| {
            let mut meta = SeriesMeta::new(id);
            meta.unit = Some(unit.into());
            meta.expected_interval_ns = Some(step);
            SeriesFrame::with_default_quality(meta, ts, values).unwrap()
        };
        let mut power = frame("power", "kW", 4 * STEP, ts60, power60);
        power.meta.ac_capacity = Some(CAP);
        let frames = [
            frame("plant", "W/m2", STEP, ts15.clone(), reference.clone()),
            frame("reference", "W/m2", STEP, ts15, reference),
            power,
        ];
        let member = |id: &str, role| GroupMember { series_id: id.into(), role };
        let g = SeriesGroup {
            id: "g-ref".into(),
            name: "Plant reference".into(),
            kind: GroupKind::Reference,
            members: vec![
                member("plant", MemberRole::Plant),
                member("reference", MemberRole::Reference),
                member("power", MemberRole::Power),
            ],
            params: serde_json::Value::Null,
        };
        let ctx = CheckContext::from_frame(&frames[0]);
        let out = PerformanceTrend::default()
            .run(
                &frames.iter().collect::<Vec<_>>(),
                &SeriesGroup { params: serde_json::json!({"min_days": 3}), ..g },
                &ctx,
            )
            .unwrap();
        assert_eq!(out.findings.len(), 1, "{:?}", out.findings);
        assert_eq!(out.findings[0].evidence["days"], 5);
        assert!((out.findings[0].evidence["drop"].as_f64().unwrap() - 0.2).abs() < 1e-2);
    }

    #[test]
    fn solar_days_follow_the_location() {
        // The same local falling PR at 150°E and at 0°: the finding has the same days and
        // drop at both longitudes.
        let days = 16usize;
        let build = |lon: f64| -> (Vec<SeriesFrame>, SeriesGroup) {
            let n = (days as i64 + 1) * PER_DAY;
            let ts: Vec<i64> = (0..n).map(|i| T0 + i * STEP).collect();
            let local = |t: i64| t + crate::solar::longitude_offset_ns(lon);
            let gain = |t: i64| {
                let d = crate::solar::solar_day(t, lon)
                    - crate::solar::solar_day(T0 + crate::solar::longitude_offset_ns(lon), lon);
                (0.9 - 0.2 * d as f64 / 15.0).clamp(0.3, 1.0)
            };
            let reference: Vec<f64> = ts.iter().map(|&t| curve(local(t))).collect();
            let plant: Vec<f64> = reference.iter().map(|v| v * 0.98).collect();
            let power: Vec<f64> = ts.iter().map(|&t| curve(local(t)) / 1000.0 * CAP * gain(t)).collect();
            let frame = |id: &str, unit: &str, values: Vec<f64>| {
                let mut meta = SeriesMeta::new(id);
                meta.unit = Some(unit.into());
                (meta.latitude, meta.longitude) = (Some(48.137), Some(lon));
                SeriesFrame::with_default_quality(meta, ts.clone(), values).unwrap()
            };
            let mut p = frame("power", "kW", power);
            p.meta.ac_capacity = Some(CAP);
            let frames = vec![frame("plant", "W/m2", plant), frame("reference", "W/m2", reference), p];
            let member = |id: &str, role| GroupMember { series_id: id.into(), role };
            let g = SeriesGroup {
                id: "g-ref".into(),
                name: "Plant reference".into(),
                kind: GroupKind::Reference,
                members: vec![
                    member("plant", MemberRole::Plant),
                    member("reference", MemberRole::Reference),
                    member("power", MemberRole::Power),
                ],
                params: serde_json::Value::Null,
            };
            (frames, g)
        };
        let run_at = |lon: f64| -> CheckOutput {
            let (f, g) = build(lon);
            let ctx = CheckContext::from_frame(&f[0]);
            PerformanceTrend::default().run(&f.iter().collect::<Vec<_>>(), &g, &ctx).unwrap()
        };
        let a = run_at(0.0);
        let b = run_at(150.0);
        for out in [&a, &b] {
            assert_eq!(out.findings.len(), 1, "{:?}", out.findings);
            let ev = &out.findings[0].evidence;
            assert_eq!(ev["rule"], "declining_pr");
            assert!((ev["first_pr"].as_f64().unwrap() - 0.9).abs() < 1e-6);
            assert!((ev["slope_per_day"].as_f64().unwrap() + 0.2 / 15.0).abs() < 1e-6);
        }
        // The UTC span covers a partial solar day at either end, so the count differs by one.
        let (da, db) = (
            a.findings[0].evidence["days"].as_u64().unwrap(),
            b.findings[0].evidence["days"].as_u64().unwrap(),
        );
        assert!(da.abs_diff(db) <= 1, "{da} vs {db}");
        assert_ne!(a.findings[0].window.start, b.findings[0].window.start);
    }

    #[test]
    fn a_group_min_days_of_two_runs_both_reference_checks() {
        // `min_days` is a parameter of checks 36 and 37 alike: a group that sets it to 2
        // (valid for `low_pr`) must not fail the trend check, which takes the same minimum.
        let (f, g) = group_frames(30, |d| 0.9 - 0.2 * d as f64 / 29.0, |_, _| true);
        let out = check(&f, &g, serde_json::json!({"min_days": 2})).unwrap();
        assert_eq!(out.findings.len(), 1, "{:?}", out.findings);
        let two = group_frames(2, |d| if d == 0 { 0.9 } else { 0.7 }, |_, _| true);
        let out = check(&two.0, &two.1, serde_json::json!({"min_days": 2})).unwrap();
        assert_eq!(out.findings.len(), 1, "{:?}", out.findings);
        assert_eq!(out.findings[0].evidence["days"], 2);
    }

    #[test]
    fn bad_params_are_invalid() {
        let (frames, g) = group_frames(5, |_| 0.8, |_, _| true);
        let bad = |params: serde_json::Value| {
            let ctx = CheckContext::from_frame(&frames[0]);
            PerformanceTrend::default()
                .run(&frames.iter().collect::<Vec<_>>(), &SeriesGroup { params, ..g.clone() }, &ctx)
                .unwrap_err()
        };
        for (key, value) in [
            ("min_irradiance", serde_json::json!(-1.0)),
            ("min_pairs", serde_json::json!(0)),
            ("max_gap", serde_json::json!(0.0)),
            ("max_gap", serde_json::json!(1.5)),
            ("max_drop", serde_json::json!(0.0)),
            ("max_drop", serde_json::json!(1.5)),
            ("min_days", serde_json::json!(1)),
        ] {
            let err = bad(serde_json::json!({ key: value }));
            assert!(err.to_string().contains(key), "{key}: {err}");
            assert!(err.to_string().contains("group g-ref"), "{err}");
        }
        let err = Registry::build_cross(ID, &serde_json::json!({"max_drop": 0})).err().unwrap();
        assert!(err.to_string().contains("max_drop"));
        let defaults = Registry::defaults(ID).unwrap();
        assert_eq!(defaults["min_irradiance"], 100.0);
        assert_eq!(defaults["max_gap"], 0.10);
        assert_eq!(defaults["max_drop"], 0.05);
        assert_eq!(defaults["min_days"], 14);
    }
}
