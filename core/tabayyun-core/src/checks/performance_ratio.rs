//! `energy.pv.performance_ratio` — the daily performance ratio of a PV plant against the
//! reference irradiance, with the gap bias of every judged day (catalogue #36, spec 068).
//!
//! A `reference` group names the plant's own irradiance sensor (role `plant`), a reference
//! measurement of the same quantity (role `reference`) and, optionally, the plant's power
//! (role `power`, in a unit of power, with `ac_capacity` in series metadata). The reference
//! and the power member are aligned on the common grid of spec 008. A bin is usable for the
//! day's insolation when the reference is finite, at least `min_irradiance` and above 0; a
//! bin is a pair when the power is finite too.
//!
//! Per solar day of the site (UTC days without a location; the plant's location, else the
//! reference's, else the power member's):
//!
//! - `E_d` = the sum of the paired power values, in power units × bins; `H_p` = the sum of
//!   the reference over the pairs; `H_a` = the sum of the reference over all its usable bins
//!   of the day (paired or not). The daily performance ratio is
//!   `PR_d = 1000 × E_d / (ac_capacity × H_p)` (power units and the interval cancel).
//! - **Gap bias.** `gap_d = 1 − H_p / H_a`: the share of the day's reference insolation whose
//!   bin has no paired power value. A day is judged when it has at least `min_pairs` pairs
//!   and `gap_d` is at most `max_gap`; a larger gap leaves the day out (no PR, no metric).
//!   The PR itself is computed over the pairs: a gap leaves it unchanged only when the
//!   missing power would have been at the pairs' ratio, and an even spread does not make
//!   the paired power representative. `gap_d` is reported per judged day as the `gap_pct`
//!   metric (and in a finding's evidence as the mean over its days): it measures the
//!   unpaired share of the reference insolation, not a bound on the PR difference.
//! - `low_pr`: a judged day at or below `pr_min` is flagged; a run of at least `min_days`
//!   flagged judged days is one finding with `days`, `mean_pr`, `worst_pr`, `worst_day`,
//!   `limit`, `gap_pct`, `from`, `to`.
//!
//! Findings go to the `power` series; a `pr` and a `gap_pct` metric are written for every
//! judged day.

use super::irradiance_limits::is_irradiance_unit;
use super::pv_clipping::is_power_unit;
use super::{metric, CheckContext, CheckOutput};
use crate::align::align;
use crate::cross::{
    in_group, member_name as name, member_with_role, num, with_group_params, CrossCheck, GroupKind,
    MemberRole, SeriesGroup,
};
use crate::error::{Error, Result};
use crate::finding::{Dimension, Finding, Severity, Window};
use crate::frame::SeriesFrame;
use crate::solar;
use crate::time::{format_utc, NS_PER_DAY};
use serde::{Deserialize, Serialize};

pub const ID: &str = "energy.pv.performance_ratio";

/// Reason a reference group without a power member is skipped.
pub const NO_POWER: &str = "no power series in the group";

#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(default)]
pub struct PerformanceRatio {
    /// W/m²; a reference bin must be at least this (and above 0) to count.
    pub min_irradiance: f64,
    /// Pairs a judged solar day needs.
    pub min_pairs: usize,
    /// Largest unpaired share of the day's reference insolation a judged day may have.
    pub max_gap: f64,
    /// Performance ratio at or below which a judged day is flagged.
    pub pr_min: f64,
    /// Judged days a low-PR episode needs.
    pub min_days: usize,
    pub severity: Severity,
}

impl Default for PerformanceRatio {
    fn default() -> Self {
        Self {
            min_irradiance: 100.0,
            min_pairs: 6,
            max_gap: 0.10,
            pr_min: 0.70,
            min_days: 7,
            severity: Severity::Medium,
        }
    }
}

/// A judged solar day: its start, its performance ratio and its gap share (0..1).
#[derive(Debug, Clone, Copy)]
pub(crate) struct Day {
    pub start: i64,
    pub pr: f64,
    pub gap: f64,
}

/// The judged solar days of a `reference` group: its optional `power` member, the name of
/// its `reference` member for summaries and the days in order (spec 068, 070).
pub(crate) struct PrDays<'a> {
    pub power: &'a SeriesFrame,
    pub reference_name: String,
    pub days: Vec<Day>,
}

/// The judged solar days of a `reference` group, shared by checks 36 and 37 (spec 070).
/// Units, the power member and its `ac_capacity` are checked before any day is built.
/// `out.skipped` receives the reason when the group cannot be judged; `None` comes back
/// then, or when no day is judged. `check_id` names the check in `MissingMetadata` and in
/// its skip reasons.
pub(crate) fn judged_days<'a>(
    check_id: &str,
    frames: &[&'a SeriesFrame],
    group: &SeriesGroup,
    min_irradiance: f64,
    min_pairs: usize,
    max_gap: f64,
    out: &mut CheckOutput,
) -> Result<Option<PrDays<'a>>> {
    // The power member is optional in the kind: a reference group without one (or with
    // one that has no data) is judged for soiling only.
    let Some(power) = member_with_role(frames, group, MemberRole::Power) else {
        out.skipped.push((check_id.into(), NO_POWER.into()));
        return Ok(None);
    };
    let Some(reference) = member_with_role(frames, group, MemberRole::Reference) else {
        return Ok(None);
    };
    let ref_unit = reference.meta.unit.as_deref().map(str::trim).filter(|u| !u.is_empty());
    if !is_irradiance_unit(ref_unit) {
        let reason = match ref_unit {
            Some(unit) => format!("{} is in {unit}, not W/m²", name(reference)),
            None => format!("{} has no unit, not W/m²", name(reference)),
        };
        out.skipped.push((check_id.into(), reason));
        return Ok(None);
    }
    if !is_power_unit(power.meta.unit.as_deref()) {
        let unit = power.meta.unit.as_deref().map(str::trim).filter(|u| !u.is_empty());
        let reason = match unit {
            Some(unit) => format!("{} is in {unit}, not a unit of power", name(power)),
            None => format!("{} has no unit, not a unit of power", name(power)),
        };
        out.skipped.push((check_id.into(), reason));
        return Ok(None);
    }
    let Some(capacity) = power.meta.capacity() else {
        return Err(Error::MissingMetadata { check: check_id.into(), field: "ac_capacity" });
    };
    let plant_location =
        member_with_role(frames, group, MemberRole::Plant).and_then(|plant| plant.meta.location());
    let location = plant_location.or_else(|| reference.meta.location()).or_else(|| power.meta.location());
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
    let (power_n, reference_n) = (power.normalized().0, reference.normalized().0);
    let aligned = align(&[&reference_n, &power_n], None);
    if aligned.grid_ns <= 0 {
        return Ok(None);
    }

    // Per solar day: sum of the reference over all its usable bins, over the pairs, the
    // paired power and the pair count.
    let mut sums: Vec<(i64, f64, f64, f64, usize)> = Vec::new(); // (day, H_all, H_pairs, E, pairs)
    for i in 0..aligned.len() {
        let (rv, pv) = (aligned.columns[0][i], aligned.columns[1][i]);
        if !(rv.is_finite() && rv >= min_irradiance && rv > 0.0) {
            continue;
        }
        let day = day_of(aligned.ts[i]);
        match sums.last_mut() {
            Some(last) if last.0 == day => {
                last.1 += rv;
                if pv.is_finite() {
                    last.2 += rv;
                    last.3 += pv;
                    last.4 += 1;
                }
            }
            _ => {
                let (hp, e, n) = if pv.is_finite() { (rv, pv, 1) } else { (0.0, 0.0, 0) };
                sums.push((day, rv, hp, e, n));
            }
        }
    }
    // A day is judged when enough of it is paired and its gap is at most `max_gap`; the
    // PR is computed over the pairs (capacity and power in the same unit, interval cancels).
    let judged: Vec<Day> = sums
        .iter()
        .filter_map(|&(number, h_all, h_pairs, energy, pairs)| {
            if pairs < min_pairs
                || !(h_all.is_finite() && h_all > 0.0)
                || !(h_pairs.is_finite() && h_pairs > 0.0)
            {
                return None;
            }
            let gap = (1.0 - h_pairs / h_all).clamp(0.0, 1.0);
            if gap > max_gap {
                return None;
            }
            let pr = 1000.0 * energy / (capacity * h_pairs);
            pr.is_finite().then(|| Day { start: day_start(number), pr, gap })
        })
        .collect();
    if judged.is_empty() {
        return Ok(None);
    }
    Ok(Some(PrDays { power, reference_name: name(reference).to_string(), days: judged }))
}

impl PerformanceRatio {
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
        if !(self.pr_min.is_finite() && self.pr_min > 0.0) {
            return Err(invalid("pr_min must be a number above 0"));
        }
        if self.min_days < 2 {
            return Err(invalid("min_days must be at least 2"));
        }
        Ok(())
    }
}

impl CrossCheck for PerformanceRatio {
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
        let Some(judged) =
            judged_days(ID, frames, group, p.min_irradiance, p.min_pairs, p.max_gap, &mut out)?
        else {
            return Ok(out);
        };
        let PrDays { power, reference_name, days: judged } = judged;
        let reference = reference_name.as_str();
        for d in &judged {
            out.metrics.push(metric(ID, power, "pr", d.start, d.pr));
            out.metrics.push(metric(ID, power, "gap_pct", d.start, d.gap * 100.0));
        }

        // Rule `low_pr`: runs of flagged judged days.
        let flagged: Vec<bool> = judged.iter().map(|d| d.pr <= p.pr_min).collect();
        let mut i = 0;
        while i < judged.len() {
            if !flagged[i] {
                i += 1;
                continue;
            }
            let s = i;
            while i + 1 < judged.len() && flagged[i + 1] {
                i += 1;
            }
            let e = i + 1;
            if e - s >= p.min_days {
                let worst = (s..e).min_by(|&a, &b| judged[a].pr.total_cmp(&judged[b].pr)).unwrap_or(s);
                let mean_pr = judged[s..e].iter().map(|d| d.pr).sum::<f64>() / (e - s) as f64;
                let gap_pct = judged[s..e].iter().map(|d| d.gap).sum::<f64>() / (e - s) as f64 * 100.0;
                let w = Window::new(judged[s].start, judged[e - 1].start.saturating_add(NS_PER_DAY));
                let mut evidence = group.evidence_base();
                evidence.extend(
                    serde_json::json!({
                        "rule": "low_pr", "days": e - s, "mean_pr": mean_pr,
                        "worst_pr": judged[worst].pr, "worst_day": judged[worst].start,
                        "limit": p.pr_min, "gap_pct": gap_pct, "from": w.start, "to": w.end,
                    })
                    .as_object()
                    .cloned()
                    .unwrap_or_default(),
                );
                let summary = format!(
                    "{} reaches a performance ratio of {} against {} over {} judged days from {}: \
                     worst {} on {}, limit {} ({} % of the insolation unpaired)",
                    name(power),
                    num(mean_pr),
                    reference,
                    e - s,
                    format_utc(w.start),
                    num(judged[worst].pr),
                    format_utc(judged[worst].start),
                    num(p.pr_min),
                    num(gap_pct),
                );
                out.findings.push(Finding::new(
                    ID,
                    &power.meta.id,
                    Dimension::Consistency,
                    p.severity,
                    w,
                    ctx.window.overlap_fraction(&w),
                    summary,
                    serde_json::Value::Object(evidence),
                ));
            }
            i += 1;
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
    const DAYS: usize = 30;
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

    /// `days` of 15-minute plant GHI, a reference at 98 % of the plant's GHI... no: the
    /// reference is the curve and the plant's sensor reads 98 % of it; the power is the
    /// reference in kW × capacity × `pr(day)`.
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
        PerformanceRatio::default().run(&frames.iter().collect::<Vec<_>>(), &g, &ctx)
    }

    fn run(frames: &[SeriesFrame; 3], group: &SeriesGroup) -> CheckOutput {
        check(frames, group, serde_json::Value::Null).unwrap()
    }

    #[test]
    fn a_constant_performance_ratio_gives_no_finding_a_pr_and_a_gap_metric() {
        let (f, g) = group_frames(DAYS, |_| 0.8, |_, _| true);
        let out = run(&f, &g);
        assert!(out.findings.is_empty(), "{:?}", out.findings);
        let pr: Vec<_> = out.metrics.iter().filter(|m| m.name == "pr").collect();
        let gap: Vec<_> = out.metrics.iter().filter(|m| m.name == "gap_pct").collect();
        assert_eq!((pr.len(), gap.len()), (DAYS, DAYS));
        assert!(pr.iter().all(|m| (m.value - 0.8).abs() < 1e-9), "{:?}", pr[0]);
        assert!(gap.iter().all(|m| m.value.abs() < 1e-12));
        assert_eq!(pr[0].series_id, "power");
        assert_eq!(pr[0].ts, T0);
        assert!(out.skipped.is_empty());
    }

    #[test]
    fn a_run_of_low_days_is_one_finding_with_its_gap() {
        // Days 5..15 read 0.6 (10 days); the gap stays a fifth of each day's insolation: the
        // pairs keep PR at 0.6 because the power is missing on the same bin everywhere.
        let (f, g) = group_frames(DAYS, |d| if (5..15).contains(&d) { 0.6 } else { 0.8 }, |_, _| true);
        let out = run(&f, &g);
        assert_eq!(out.findings.len(), 1, "{:?}", out.findings);
        let finding = &out.findings[0];
        assert_eq!(finding.series_id, "power");
        assert_eq!(finding.dimension, Dimension::Consistency);
        let w = &finding.window;
        assert_eq!(w.start, T0 + 5 * 86_400_000_000_000);
        assert_eq!(w.end, T0 + 15 * 86_400_000_000_000);
        let ev = &finding.evidence;
        assert_eq!(ev["rule"], "low_pr");
        assert_eq!(ev["days"], 10);
        assert!((ev["mean_pr"].as_f64().unwrap() - 0.6).abs() < 1e-9);
        assert!((ev["worst_pr"].as_f64().unwrap() - 0.6).abs() < 1e-9);
        assert_eq!(ev["worst_day"], T0 + 5 * 86_400_000_000_000);
        assert!((ev["limit"].as_f64().unwrap() - 0.7).abs() < 1e-9);
        assert!(ev["gap_pct"].as_f64().unwrap().abs() < 1e-9);
        assert_eq!(ev["group_id"], "g-ref");
        assert_eq!(ev["members"], serde_json::json!(["plant", "reference", "power"]));
    }

    #[test]
    fn a_short_or_a_mild_low_run_is_not_reported() {
        // Six low days: shorter than `min_days`.
        let (f, g) = group_frames(DAYS, |d| if (5..11).contains(&d) { 0.6 } else { 0.8 }, |_, _| true);
        assert!(run(&f, &g).findings.is_empty());

        // Ten days at 0.72: above `pr_min`.
        let (f, g) = group_frames(DAYS, |d| if (5..15).contains(&d) { 0.72 } else { 0.8 }, |_, _| true);
        assert!(run(&f, &g).findings.is_empty());
    }

    #[test]
    fn a_day_with_too_large_a_gap_is_not_judged_and_leaves_the_pr_alone() {
        // Every fifth daylight bin of day 3 has no power: a fifth of the insolation is
        // unpaired, above `max_gap` 0.1 → day 3 has no PR and no gap metric.
        let (f, g) = group_frames(
            DAYS,
            |_| 0.8,
            |i, d| {
                let bin = (i % PER_DAY as usize) as i64;
                let daylight = (24..72).contains(&bin);
                !(d == 3 && daylight && bin % 5 == 0)
            },
        );
        let out = run(&f, &g);
        let pr: Vec<_> = out.metrics.iter().filter(|m| m.name == "pr").collect();
        assert_eq!(pr.len(), DAYS - 1);
        assert!(pr.iter().all(|m| m.ts != T0 + 3 * 86_400_000_000_000));

        // Two daylight bins (40 and 60) missing every day: about 5 % of the insolation is
        // unpaired, under `max_gap`; the PR over the pairs is still 0.8 and the gap is
        // reported per day.
        let (f, g) = group_frames(
            DAYS,
            |_| 0.8,
            |i, _| {
                let bin = (i % PER_DAY as usize) as i64;
                !(bin == 40 || bin == 60)
            },
        );
        let out = run(&f, &g);
        assert!(out.findings.is_empty());
        let pr: Vec<_> = out.metrics.iter().filter(|m| m.name == "pr").collect();
        let gap: Vec<_> = out.metrics.iter().filter(|m| m.name == "gap_pct").collect();
        assert_eq!((pr.len(), gap.len()), (DAYS, DAYS));
        assert!(pr.iter().all(|m| (m.value - 0.8).abs() < 1e-9));
        assert!(gap.iter().all(|m| (4.5..5.8).contains(&m.value)), "{:?}", gap[0]);

        // A gap at noon (the curve's peak) weighs more than one near dawn for the same
        // number of missing bins: the gap share follows the insolation, not the bin count.
        let (f, g) = group_frames(
            DAYS,
            |_| 0.8,
            |i, d| {
                let bin = (i % PER_DAY as usize) as i64;
                !(d == 0 && (bin == 48 || bin == 50))
            },
        );
        let out = run(&f, &g);
        let gap0 = out.metrics.iter().find(|m| m.name == "gap_pct").unwrap().value;
        assert!(gap0 > 6.0, "{gap0}");
    }

    #[test]
    fn units_members_and_capacity_are_checked_before_any_day_is_built() {
        let (f, g) = group_frames(10, |_| 0.8, |_, _| true);

        let mut bad_ref = f.clone();
        bad_ref[1].meta.unit = Some("kW/m2".into());
        let out = run(&bad_ref, &g);
        assert!(out.findings.is_empty() && out.metrics.is_empty());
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

        // A reference group without a power member is skipped, and so is one whose power
        // member has no data (the registry hands an empty frame over for an optional member).
        let (f, mut g2) = group_frames(10, |_| 0.8, |_, _| true);
        g2.members.pop();
        let ctx = CheckContext::from_frame(&f[0]);
        let out = PerformanceRatio::default().run(&f[..2].iter().collect::<Vec<_>>(), &g2, &ctx).unwrap();
        assert_eq!(out.skipped, vec![(ID.to_string(), NO_POWER.to_string())]);
        assert!(out.metrics.is_empty() && out.findings.is_empty());
    }

    #[test]
    fn members_with_different_intervals_align_on_the_coarser_one() {
        // Power hourly at the mean of its four quarters: the hourly PR is the 15-minute one.
        let days = 5usize;
        let n = days as i64 * PER_DAY;
        let ts15: Vec<i64> = (0..n).map(|i| T0 + i * STEP).collect();
        let ts60: Vec<i64> = (0..n / 4).map(|i| T0 + i * 4 * STEP).collect();
        let reference: Vec<f64> = ts15.iter().map(|&t| curve(t)).collect();
        let power60: Vec<f64> = ts60
            .iter()
            .map(|&t| (0..4).map(|k| curve(t + k * STEP)).sum::<f64>() / 4.0 / 1000.0 * CAP * 0.8)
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
        let out = PerformanceRatio::default().run(&frames.iter().collect::<Vec<_>>(), &g, &ctx).unwrap();
        assert!(out.findings.is_empty());
        let pr: Vec<_> = out.metrics.iter().filter(|m| m.name == "pr").collect();
        assert_eq!(pr.len(), days);
        assert!(pr.iter().all(|m| (m.value - 0.8).abs() < 1e-9), "{:?}", pr[0]);
    }

    #[test]
    fn solar_days_follow_the_location() {
        // The same local curve at 150°E and at 0°: the low days are the same solar days.
        let days = 16usize;
        let build = |lon: f64| -> (Vec<SeriesFrame>, SeriesGroup) {
            let n = (days as i64 + 1) * PER_DAY;
            let ts: Vec<i64> = (0..n).map(|i| T0 + i * STEP).collect();
            let local = |t: i64| t + solar::longitude_offset_ns(lon);
            let gain = |t: i64| {
                let d =
                    solar::solar_day(t, lon) - solar::solar_day(T0 + solar::longitude_offset_ns(lon), lon);
                if (2..11).contains(&d) {
                    0.6
                } else {
                    0.8
                }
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
            PerformanceRatio::default().run(&f.iter().collect::<Vec<_>>(), &g, &ctx).unwrap()
        };
        let a = run_at(0.0);
        let b = run_at(150.0);
        for out in [&a, &b] {
            assert_eq!(out.findings.len(), 1, "{:?}", out.findings);
            assert_eq!(out.findings[0].evidence["rule"], "low_pr");
            assert_eq!(out.findings[0].evidence["days"], 9);
            assert!((out.findings[0].evidence["mean_pr"].as_f64().unwrap() - 0.6).abs() < 1e-6);
        }
        assert!(a.metrics.iter().all(|m| b.metrics.iter().all(|n| n.ts != m.ts)));
    }

    #[test]
    fn bad_params_are_invalid() {
        let (frames, g) = group_frames(5, |_| 0.8, |_, _| true);
        let bad = |params: serde_json::Value| {
            let ctx = CheckContext::from_frame(&frames[0]);
            PerformanceRatio::default()
                .run(&frames.iter().collect::<Vec<_>>(), &SeriesGroup { params, ..g.clone() }, &ctx)
                .unwrap_err()
        };
        for (key, value) in [
            ("min_irradiance", serde_json::json!(-1.0)),
            ("min_pairs", serde_json::json!(0)),
            ("max_gap", serde_json::json!(0.0)),
            ("max_gap", serde_json::json!(1.5)),
            ("pr_min", serde_json::json!(-0.1)),
            ("min_days", serde_json::json!(1)),
        ] {
            let err = bad(serde_json::json!({ key: value }));
            assert!(err.to_string().contains(key), "{key}: {err}");
            assert!(err.to_string().contains("group g-ref"), "{err}");
        }
        // The registry refuses a bad parameter when the check is built.
        let err = Registry::build_cross(ID, &serde_json::json!({"max_gap": 0})).err().unwrap();
        assert!(err.to_string().contains("max_gap"));
        let defaults = Registry::defaults(ID).unwrap();
        assert_eq!(defaults["min_irradiance"], 100.0);
        assert_eq!(defaults["max_gap"], 0.10);
        assert_eq!(defaults["pr_min"], 0.70);
        assert_eq!(defaults["min_days"], 7);
    }
}
