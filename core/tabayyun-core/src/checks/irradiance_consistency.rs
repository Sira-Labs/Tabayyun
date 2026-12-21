//! `energy.pv.irradiance_consistency` — global, direct and diffuse irradiance that do not
//! agree (catalogue #27b, spec 043, ADR-0022).
//!
//! The group part of check 27: an `irradiance` group names the GHI series of a site and its
//! DNI and/or DHI series; the site's location is the GHI member's. On the aligned grid of
//! the members (spec 008) two comparisons of the BSRN quality control (Long & Dutton) run,
//! each where the members it needs have values, the sun is less than 93° from the zenith and
//! the irradiance is above `min_irradiance`:
//!
//! - `component_sum` (GHI, DNI and DHI): GHI / (DNI·max(cos Z, 0) + DHI) deviates from 1 by
//!   more than `sum_tolerance` (zenith below 75°) or `sum_tolerance_low_sun` (75° to 93°). With
//!   the sun below the horizon the direct term is 0, not negative. The sum, too, must be
//!   above `min_irradiance`.
//! - `diffuse_ratio` (GHI and DHI): DHI / GHI is above `diffuse_ratio_max` (zenith below 75°)
//!   or `diffuse_ratio_max_low_sun` (75° to 93°).
//!
//! Flagged bins that follow each other form an episode of at least `min_duration`; a bin
//! that passes, or where the comparison does not apply, ends it (`cross::runs`). The solar
//! position of a bin is that of its start. Findings go to the GHI series.
//!
//! DNI and DHI are optional members: one without data is absent, and the rule that needs it
//! does not run. Every member a rule uses must be in W/m² (the spellings of check 27; nothing
//! is converted): otherwise the check is skipped for the group, naming the member and its unit.

use super::irradiance_limits::is_irradiance_unit;
use super::{duration_param, CheckContext, CheckOutput};
use crate::align::align;
use crate::cross::{
    in_group, member_name as name, member_with_role, num, runs, with_group_params, CrossCheck, GroupKind,
    MemberRole, SeriesGroup,
};
use crate::error::{Error, Result};
use crate::finding::{Dimension, Finding, Severity};
use crate::frame::SeriesFrame;
use crate::solar;
use crate::time::{format_duration, format_utc};
use serde::{Deserialize, Serialize};

pub const ID: &str = "energy.pv.irradiance_consistency";
/// Zenith (degrees) below which the tighter limits apply, and above which nothing is compared.
const HIGH_SUN_ZENITH: f64 = 75.0;
const MAX_ZENITH: f64 = 93.0;

#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(default)]
pub struct IrradianceConsistency {
    /// Allowed deviation of GHI / (DNI·cos Z + DHI) from 1 at zenith < 75°.
    pub sum_tolerance: f64,
    /// The same at 75° ≤ zenith < 93°.
    pub sum_tolerance_low_sun: f64,
    /// Largest DHI / GHI at zenith < 75°.
    pub diffuse_ratio_max: f64,
    /// The same at 75° ≤ zenith < 93°.
    pub diffuse_ratio_max_low_sun: f64,
    /// Both rules only where GHI (and the component sum) is above this, W/m².
    pub min_irradiance: f64,
    /// Shortest episode.
    pub min_duration: String,
    pub severity: Severity,
}

impl Default for IrradianceConsistency {
    fn default() -> Self {
        Self {
            sum_tolerance: 0.08,
            sum_tolerance_low_sun: 0.15,
            diffuse_ratio_max: 1.05,
            diffuse_ratio_max_low_sun: 1.10,
            min_irradiance: 50.0,
            min_duration: "30m".into(),
            severity: Severity::Medium,
        }
    }
}

/// One bin in which a rule applied: its ratio, the limit of its zenith band and how far the
/// ratio is beyond it (not above 0: the bin passes).
#[derive(Debug, Clone, Copy)]
struct Bin {
    ts: i64,
    ratio: f64,
    limit: f64,
    excess: f64,
    zenith: f64,
}

impl IrradianceConsistency {
    /// What the check refuses whatever the group: the registry calls it when the check is
    /// built, so that such a configuration is not saved; `run` calls it again on the check's
    /// params with the group's on top. Returns `min_duration` in ns.
    pub(crate) fn validate(&self) -> Result<i64> {
        let invalid = |reason: &str| Error::InvalidParams { check: ID.into(), reason: reason.into() };
        for (key, v) in
            [("sum_tolerance", self.sum_tolerance), ("sum_tolerance_low_sun", self.sum_tolerance_low_sun)]
        {
            if !(v.is_finite() && v >= 0.0) {
                return Err(invalid(&format!("{key} must be a number of 0 or more")));
            }
        }
        for (key, v) in [
            ("diffuse_ratio_max", self.diffuse_ratio_max),
            ("diffuse_ratio_max_low_sun", self.diffuse_ratio_max_low_sun),
        ] {
            if !(v.is_finite() && v > 0.0) {
                return Err(invalid(&format!("{key} must be a number above 0")));
            }
        }
        if !(self.min_irradiance.is_finite() && self.min_irradiance >= 0.0) {
            return Err(invalid("min_irradiance must be a number of 0 or more"));
        }
        if self.min_duration.trim().is_empty() {
            return Ok(0);
        }
        Ok(duration_param(ID, "min_duration", &self.min_duration)?.max(0))
    }
}

impl CrossCheck for IrradianceConsistency {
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
        &[GroupKind::Irradiance]
    }

    fn run(&self, frames: &[&SeriesFrame], group: &SeriesGroup, ctx: &CheckContext) -> Result<CheckOutput> {
        let p = with_group_params(self, ID, group)?;
        let min_duration = p.validate().map_err(in_group(group))?;
        let mut out = CheckOutput::default();
        let Some(ghi) = member_with_role(frames, group, MemberRole::Ghi) else {
            return Ok(out);
        };
        // DNI and DHI count when they have a row the alignment would use: one whose rows are
        // all of uncertain quality is absent, before its unit is looked at.
        let aligns =
            |f: &&SeriesFrame| f.values.iter().zip(&f.quality).any(|(v, q)| v.is_finite() && q.is_usable());
        let dni = member_with_role(frames, group, MemberRole::Dni).filter(aligns);
        let Some(dhi) = member_with_role(frames, group, MemberRole::Dhi).filter(aligns) else {
            return Ok(out); // GHI and DNI alone: neither rule has what it needs
        };
        for member in [Some(ghi), Some(dhi), dni].into_iter().flatten() {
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
        let Some((lat, lon)) = ghi.meta.location() else {
            return Err(Error::MissingMetadata { check: ID.into(), field: "latitude" });
        };
        // Normalised first: a sample repeated at one timestamp counts once in its bin's mean.
        let members: Vec<SeriesFrame> =
            [Some(ghi), Some(dhi), dni].into_iter().flatten().map(|f| f.normalized().0).collect();
        let aligned = align(&members.iter().collect::<Vec<_>>(), None);
        if aligned.grid_ns <= 0 {
            return Ok(out);
        }

        let (mut sum, mut diffuse): (Vec<Bin>, Vec<Bin>) = (Vec::new(), Vec::new());
        for i in 0..aligned.len() {
            let (g, d) = (aligned.columns[0][i], aligned.columns[1][i]);
            if !(g.is_finite() && d.is_finite() && g > p.min_irradiance) {
                continue;
            }
            let ts = aligned.ts[i];
            let pos = solar::position(ts, lat, lon);
            if pos.zenith_deg >= MAX_ZENITH {
                continue;
            }
            let high_sun = pos.zenith_deg < HIGH_SUN_ZENITH;
            let limit = if high_sun { p.diffuse_ratio_max } else { p.diffuse_ratio_max_low_sun };
            diffuse.push(Bin { ts, ratio: d / g, limit, excess: d / g - limit, zenith: pos.zenith_deg });
            let Some(b) = aligned.columns.get(2).map(|c| c[i]).filter(|b| b.is_finite()) else {
                continue;
            };
            let components = b * pos.cos_zenith.max(0.0) + d;
            if components > p.min_irradiance {
                let limit = if high_sun { p.sum_tolerance } else { p.sum_tolerance_low_sun };
                let ratio = g / components;
                sum.push(Bin {
                    ts,
                    ratio,
                    limit,
                    excess: (ratio - 1.0).abs() - limit,
                    zenith: pos.zenith_deg,
                });
            }
        }

        for (rule, bins) in [("component_sum", &sum), ("diffuse_ratio", &diffuse)] {
            let ts: Vec<i64> = bins.iter().map(|b| b.ts).collect();
            let flagged: Vec<bool> = bins.iter().map(|b| b.excess > 0.0).collect();
            for ep in runs(&ts, &flagged, aligned.grid_ns, min_duration) {
                let Some(worst) =
                    ep.bins.iter().map(|&k| bins[k]).reduce(|a, b| if b.excess > a.excess { b } else { a })
                else {
                    continue;
                };
                let span = format!(
                    "for {} from {}",
                    format_duration(ep.window.duration()),
                    format_utc(ep.window.start)
                );
                let summary = if rule == "component_sum" {
                    format!(
                        "{} does not agree with its components {span}: at {} it is {} % {} the sum of \
                         direct and diffuse irradiance (allowed {} % with the sun at {}° from the zenith)",
                        name(ghi),
                        format_utc(worst.ts),
                        num((worst.ratio - 1.0).abs() * 100.0),
                        if worst.ratio > 1.0 { "above" } else { "below" },
                        num(worst.limit * 100.0),
                        num(worst.zenith),
                    )
                } else {
                    format!(
                        "{} is above {} {span}: at {} diffuse irradiance is {} times the global \
                         irradiance (allowed {} with the sun at {}° from the zenith)",
                        name(dhi),
                        name(ghi),
                        format_utc(worst.ts),
                        num(worst.ratio),
                        num(worst.limit),
                        num(worst.zenith),
                    )
                };
                let mut evidence = group.evidence_base();
                evidence.extend(
                    serde_json::json!({
                        "rule": rule, "samples": ep.bins.len(), "worst_ratio": worst.ratio,
                        "limit": worst.limit, "worst_ts": worst.ts, "zenith_at_worst": worst.zenith,
                    })
                    .as_object()
                    .cloned()
                    .unwrap_or_default(),
                );
                out.findings.push(Finding::new(
                    ID,
                    &ghi.meta.id,
                    Dimension::Consistency,
                    p.severity,
                    ep.window,
                    ctx.window.overlap_fraction(&ep.window),
                    summary,
                    serde_json::Value::Object(evidence),
                ));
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
    use crate::solar::testutil::sky;
    use crate::time::{NS_PER_MIN, NS_PER_SEC};

    const T0: i64 = 1_718_841_600 * NS_PER_SEC; // 2024-06-20T00:00Z
    const STEP: i64 = 10 * NS_PER_MIN;
    const N: usize = 3 * 144;
    const LAT: f64 = 48.137;
    const LON: f64 = 11.575;
    /// 2024-06-21 10:00Z: an hour before solar noon, zenith about 28°.
    const MORNING: usize = 144 + 60;

    /// Three days of ten-minute GHI, DNI and DHI of one site whose sky has the diffuse share
    /// `diffuse`: the three agree exactly.
    fn site(diffuse: f64) -> [SeriesFrame; 3] {
        let ts: Vec<i64> = (0..N as i64).map(|i| T0 + i * STEP).collect();
        let sky: Vec<(f64, f64, f64)> = ts.iter().map(|&t| sky(t, LAT, LON, diffuse)).collect();
        let frame = |id: &str, name: &str, values: Vec<f64>| {
            let mut meta = SeriesMeta::new(id);
            meta.name = Some(name.into());
            meta.unit = Some("W/m2".into());
            (meta.latitude, meta.longitude) = (Some(LAT), Some(LON));
            SeriesFrame::with_default_quality(meta, ts.clone(), values).unwrap()
        };
        [
            frame("ghi", "Site 3 GHI", sky.iter().map(|s| s.0).collect()),
            frame("dni", "Site 3 DNI", sky.iter().map(|s| s.1).collect()),
            frame("dhi", "Site 3 DHI", sky.iter().map(|s| s.2).collect()),
        ]
    }

    fn group(params: serde_json::Value) -> SeriesGroup {
        let member = |id: &str, role| GroupMember { series_id: id.into(), role };
        SeriesGroup {
            id: "g-s3".into(),
            name: "Site 3".into(),
            kind: GroupKind::Irradiance,
            members: vec![
                member("ghi", MemberRole::Ghi),
                member("dni", MemberRole::Dni),
                member("dhi", MemberRole::Dhi),
            ],
            params,
        }
    }

    fn check(frames: &[SeriesFrame; 3], params: serde_json::Value) -> Result<CheckOutput> {
        let ctx = CheckContext::from_frame(&frames[0]);
        IrradianceConsistency::default().run(&frames.iter().collect::<Vec<_>>(), &group(params), &ctx)
    }

    fn run(frames: &[SeriesFrame; 3]) -> CheckOutput {
        check(frames, serde_json::Value::Null).unwrap()
    }

    fn rules(out: &CheckOutput) -> Vec<&str> {
        out.findings.iter().map(|f| f.evidence["rule"].as_str().unwrap()).collect()
    }

    fn zenith(i: usize) -> f64 {
        solar::position(T0 + i as i64 * STEP, LAT, LON).zenith_deg
    }

    #[test]
    fn a_consistent_ghi_dni_dhi_group_passes() {
        for diffuse in [0.1, 0.4, 1.0] {
            let out = run(&site(diffuse));
            assert_eq!(out, CheckOutput::default(), "diffuse share {diffuse}");
        }
    }

    #[test]
    fn dhi_scaled_by_1_3_for_two_hours_gives_component_sum() {
        // A hazy sky, 40 % diffuse: the sum of the components grows by 12 %, and DHI stays
        // below GHI.
        let mut frames = site(0.4);
        for v in &mut frames[2].values[MORNING..MORNING + 12] {
            *v *= 1.3;
        }
        let out = run(&frames);
        assert_eq!(out.findings.len(), 1, "{:?}", out.findings);
        let f = &out.findings[0];
        assert_eq!((f.check_id.as_str(), f.series_id.as_str()), (ID, "ghi"));
        assert_eq!((f.dimension, f.severity), (Dimension::Consistency, Severity::Medium));
        let start = T0 + MORNING as i64 * STEP;
        assert_eq!((f.window.start, f.window.end), (start, start + 12 * STEP));
        let ratio = 1.0 / (0.6 + 0.4 * 1.3);
        assert!((f.evidence["worst_ratio"].as_f64().unwrap() - ratio).abs() < 1e-9);
        let mut evidence = f.evidence.clone();
        evidence["worst_ratio"] = serde_json::Value::Null;
        let worst = f.evidence["worst_ts"].as_i64().unwrap();
        assert!((start..start + 12 * STEP).contains(&worst));
        assert_eq!(
            evidence,
            serde_json::json!({
                "group_id": "g-s3", "group_name": "Site 3", "members": ["ghi", "dni", "dhi"],
                "rule": "component_sum", "samples": 12, "worst_ratio": null, "limit": 0.08,
                "worst_ts": worst, "zenith_at_worst": solar::position(worst, LAT, LON).zenith_deg,
            })
        );
        assert!(
            f.summary.starts_with(
                "Site 3 GHI does not agree with its components for 2h from 2024-06-21 10:00Z: at 2024-06-21 "
            ) && f
                .summary
                .contains("it is 10.7 % below the sum of direct and diffuse irradiance (allowed 8 %"),
            "{}",
            f.summary
        );
        assert!(out.metrics.is_empty() && out.skipped.is_empty());
    }

    #[test]
    fn dhi_above_ghi_gives_diffuse_ratio_as_well() {
        // An overcast sky, 90 % diffuse: scaled by 1.3 the diffuse series reads 1.17 × GHI.
        let mut frames = site(0.9);
        for v in &mut frames[2].values[MORNING..MORNING + 12] {
            *v *= 1.3;
        }
        let out = run(&frames);
        assert_eq!(rules(&out), vec!["component_sum", "diffuse_ratio"], "{:?}", out.findings);
        let d = &out.findings[1];
        assert_eq!(d.series_id, "ghi");
        assert_eq!((&d.evidence["samples"], &d.evidence["limit"]), (&12.into(), &1.05.into()));
        assert!((d.evidence["worst_ratio"].as_f64().unwrap() - 1.17).abs() < 1e-9);
        assert!(
            d.summary.starts_with("Site 3 DHI is above Site 3 GHI for 2h from 2024-06-21 10:00Z: at ")
                && d.summary.contains("diffuse irradiance is 1.17 times the global irradiance (allowed 1.05"),
            "{}",
            d.summary
        );
    }

    #[test]
    fn below_50_w_m2_nothing_is_compared() {
        // The first two hours after sunrise of the second day: GHI stays below 50 W/m².
        let mut frames = site(0.9);
        let low: Vec<usize> = (144..288).filter(|&k| (0.1..50.0).contains(&frames[0].values[k])).collect();
        assert!(low.len() >= 6, "{low:?}");
        for &k in &low {
            frames[2].values[k] *= 3.0;
        }
        assert!(run(&frames).findings.is_empty());
        // With the threshold at 5 W/m² the same bins are compared.
        let out = check(&frames, serde_json::json!({"min_irradiance": 5, "min_duration": ""})).unwrap();
        assert!(rules(&out).contains(&"diffuse_ratio") && rules(&out).contains(&"component_sum"));
        // A night-time offset on all three series is nothing either.
        let mut frames = site(0.4);
        for f in &mut frames {
            f.values[144..150].fill(40.0);
        }
        frames[2].values[144..150].fill(49.0);
        assert!(run(&frames).findings.is_empty());
    }

    #[test]
    fn a_group_without_dni_runs_the_diffuse_rule_only() {
        let pair = |frames: &[SeriesFrame; 3]| {
            let mut g = group(serde_json::Value::Null);
            g.members.remove(1);
            let ctx = CheckContext::from_frame(&frames[0]);
            IrradianceConsistency::default().run(&[&frames[0], &frames[2]], &g, &ctx).unwrap()
        };
        let mut frames = site(0.9);
        for v in &mut frames[2].values[MORNING..MORNING + 12] {
            *v *= 1.3;
        }
        let out = pair(&frames);
        assert_eq!(rules(&out), vec!["diffuse_ratio"]);
        assert_eq!(out.findings[0].evidence["members"], serde_json::json!(["ghi", "dhi"]));
        // The fault that only the sum shows is not found without DNI.
        let mut frames = site(0.4);
        for v in &mut frames[2].values[MORNING..MORNING + 12] {
            *v *= 1.3;
        }
        assert!(pair(&frames).findings.is_empty());
        // GHI and DNI alone: nothing to compare.
        let mut g = group(serde_json::Value::Null);
        g.members.remove(2);
        frames[1].values[MORNING..MORNING + 12].fill(0.0);
        let ctx = CheckContext::from_frame(&frames[0]);
        let out = IrradianceConsistency::default().run(&[&frames[0], &frames[1]], &g, &ctx).unwrap();
        assert_eq!(out, CheckOutput::default());
    }

    #[test]
    fn low_sun_has_the_wider_limits() {
        // 12 % too much global irradiance: outside 8 % with the sun high, inside 15 % below 75°.
        let high = MORNING;
        let low = (144..288).find(|&k| zenith(k) < 83.0).unwrap();
        assert!(zenith(low + 3) > 75.0 && site(0.4)[0].values[low] > 60.0, "{}", zenith(low));
        for (at, expected) in [(high, 1), (low, 0)] {
            let mut frames = site(0.4);
            for v in &mut frames[0].values[at..at + 4] {
                *v *= 1.12;
            }
            let out = run(&frames);
            assert_eq!(out.findings.len(), expected, "zenith {}: {:?}", zenith(at), out.findings);
        }
        // 20 % is outside both; the limit in the evidence is the one of the worst bin's band.
        let mut frames = site(0.4);
        for v in &mut frames[0].values[low..low + 4] {
            *v *= 1.2;
        }
        let out = run(&frames);
        assert_eq!(rules(&out), vec!["component_sum"]);
        assert_eq!(out.findings[0].evidence["limit"], 0.15);
        assert!(out.findings[0].summary.contains("20 % above the sum"), "{}", out.findings[0].summary);
        // Diffuse above global by 8 %: a finding with the sun high, none with it low.
        for (at, expected) in [(high, vec!["diffuse_ratio"]), (low, vec![])] {
            let mut frames = site(1.0);
            for v in &mut frames[2].values[at..at + 4] {
                *v *= 1.08; // the sum is 7.4 % off: inside its tolerance
            }
            let out = run(&frames);
            assert_eq!(rules(&out), expected, "zenith {}", zenith(at));
        }
    }

    #[test]
    fn runs_are_not_joined_across_bins_that_pass() {
        // Two runs of 40 minutes with one consistent bin between them.
        let mut frames = site(0.4);
        for k in (MORNING..MORNING + 9).filter(|k| *k != MORNING + 4) {
            frames[2].values[k] *= 1.3;
        }
        let out = run(&frames);
        let windows: Vec<(i64, i64)> = out.findings.iter().map(|f| (f.window.start, f.window.end)).collect();
        let at = |k: usize| T0 + k as i64 * STEP;
        assert_eq!(windows, vec![(at(MORNING), at(MORNING + 4)), (at(MORNING + 5), at(MORNING + 9))]);
        // Neither is an hour long, and together they are not one episode.
        assert!(check(&frames, serde_json::json!({"min_duration": "1h"})).unwrap().findings.is_empty());
        // A bin without a DNI value ends a run as well.
        let mut frames = site(0.4);
        for v in &mut frames[2].values[MORNING..MORNING + 9] {
            *v *= 1.3;
        }
        frames[1].values[MORNING + 4] = f64::NAN;
        assert_eq!(run(&frames).findings.len(), 2);
        // Twenty minutes are shorter than the default minimum of 30.
        let mut frames = site(0.4);
        for v in &mut frames[2].values[MORNING..MORNING + 2] {
            *v *= 1.3;
        }
        assert!(run(&frames).findings.is_empty());
        assert_eq!(check(&frames, serde_json::json!({"min_duration": ""})).unwrap().findings.len(), 1);
    }

    #[test]
    fn a_sample_repeated_at_one_timestamp_counts_once() {
        // A repeated sample with another value would move its bin's mean.
        let mut frames = site(0.4);
        let dhi = &mut frames[2];
        for k in MORNING..MORNING + 6 {
            dhi.ts.push(dhi.ts[k]);
            dhi.values.push(dhi.values[k] * 3.0);
            dhi.quality.push(dhi.quality[k]);
        }
        assert!(run(&frames).findings.is_empty());
    }

    #[test]
    fn the_groups_params_override_the_checks() {
        let mut frames = site(0.4);
        for v in &mut frames[2].values[MORNING..MORNING + 12] {
            *v *= 1.3;
        }
        assert!(check(&frames, serde_json::json!({"sum_tolerance": 0.2})).unwrap().findings.is_empty());
        let out = check(&frames, serde_json::json!({"severity": "high", "unknown": 1})).unwrap();
        assert_eq!(out.findings[0].severity, Severity::High);
    }

    #[test]
    fn the_location_is_the_ghi_members() {
        let mut frames = site(0.4);
        for v in &mut frames[2].values[MORNING..MORNING + 12] {
            *v *= 1.3;
        }
        // The other members need none.
        for f in &mut frames[1..] {
            (f.meta.latitude, f.meta.longitude) = (None, None);
        }
        assert_eq!(run(&frames).findings.len(), 1);
        (frames[0].meta.latitude, frames[0].meta.longitude) = (None, None);
        let err = check(&frames, serde_json::Value::Null).unwrap_err();
        assert!(matches!(err, Error::MissingMetadata { ref check, field: "latitude" } if check == ID));
    }

    #[test]
    fn the_affected_fraction_is_the_part_of_the_episode_inside_the_window() {
        // Two hours of a scaled DHI; the run's window starts in their middle and is four hours long.
        let mut frames = site(0.4);
        for v in &mut frames[2].values[MORNING..MORNING + 12] {
            *v *= 1.3;
        }
        let start = T0 + (MORNING as i64 + 6) * STEP;
        let window = crate::finding::Window::new(start, start + 24 * STEP);
        let ctx = CheckContext { now_ns: window.end, window, profile: None, shut_in: None };
        let refs: Vec<&SeriesFrame> = frames.iter().collect();
        let out = IrradianceConsistency::default().run(&refs, &group(serde_json::Value::Null), &ctx).unwrap();
        assert_eq!(out.findings.len(), 1, "{:?}", out.findings);
        assert_eq!(out.findings[0].window.duration(), 12 * STEP);
        // One hour of four, at the weight of a medium finding (0.3).
        assert!((out.findings[0].score_impact - 0.3 * 0.25).abs() < 1e-9, "{}", out.findings[0].score_impact);
    }

    #[test]
    fn a_member_in_another_unit_skips_the_group_with_its_name_and_unit() {
        let mut scaled = site(0.4);
        for v in &mut scaled[2].values[MORNING..MORNING + 12] {
            *v *= 1.3;
        }
        assert_eq!(run(&scaled).findings.len(), 1);
        // Each member in turn in kW/m²: nothing is compared, and the skip names it.
        for (k, name) in [(0, "Site 3 GHI"), (1, "Site 3 DNI"), (2, "Site 3 DHI")] {
            let mut frames = scaled.clone();
            frames[k].meta.unit = Some("kW/m2".into());
            let out = run(&frames);
            assert_eq!(out.skipped, vec![(ID.to_string(), format!("{name} is in kW/m2, not W/m²"))]);
            assert!(out.findings.is_empty() && out.metrics.is_empty());
        }
        let mut frames = scaled.clone();
        frames[2].meta.unit = None;
        assert_eq!(run(&frames).skipped[0].1, "Site 3 DHI has no unit, not W/m²");
        frames[2].meta.unit = Some("  ".into());
        assert_eq!(run(&frames).skipped[0].1, "Site 3 DHI has no unit, not W/m²");
        // The unit comes before the location.
        (frames[0].meta.latitude, frames[0].meta.longitude) = (None, None);
        assert_eq!(run(&frames).skipped.len(), 1);
        // The spellings of check 27 are all W/m².
        let mut frames = scaled.clone();
        for (f, unit) in frames.iter_mut().zip(["W/m²", "w m-2", "W·m-2"]) {
            f.meta.unit = Some(unit.into());
        }
        assert_eq!(run(&frames).findings.len(), 1);
        // A member no rule uses may be in any unit: DNI without data is absent.
        let mut frames = site(0.9);
        for v in &mut frames[2].values[MORNING..MORNING + 12] {
            *v *= 1.3;
        }
        frames[1].meta.unit = Some("kW".into());
        frames[1].values.fill(f64::NAN);
        let out = run(&frames);
        assert!(out.skipped.is_empty());
        assert_eq!(rules(&out), vec!["diffuse_ratio"]);
    }

    #[test]
    fn an_optional_member_without_usable_rows_is_absent() {
        // An overcast sky with DHI 30 % high: both rules find it with all three members.
        let mut frames = site(0.9);
        for v in &mut frames[2].values[MORNING..MORNING + 12] {
            *v *= 1.3;
        }
        assert_eq!(rules(&run(&frames)), vec!["component_sum", "diffuse_ratio"]);
        let empty =
            |f: &SeriesFrame| SeriesFrame::with_default_quality(f.meta.clone(), vec![], vec![]).unwrap();
        // DNI declared but empty, all NaN or all of bad quality: the diffuse rule still runs.
        let mut no_rows = frames.clone();
        no_rows[1] = empty(&frames[1]);
        let mut all_nan = frames.clone();
        all_nan[1].values.fill(f64::NAN);
        let mut all_bad = frames.clone();
        all_bad[1].quality.fill(crate::Quality::Bad);
        for variant in [&no_rows, &all_nan, &all_bad] {
            let out = run(variant);
            assert_eq!(rules(&out), vec!["diffuse_ratio"], "{:?}", out.findings);
            assert!(out.skipped.is_empty());
        }
        // DNI in another unit and with rows of uncertain quality only: absent before its unit
        // is looked at, so the diffuse rule still runs and nothing is skipped.
        let mut uncertain = frames.clone();
        uncertain[1].quality.fill(crate::Quality::Uncertain);
        uncertain[1].meta.unit = Some("kW/m2".into());
        let out = run(&uncertain);
        assert_eq!(rules(&out), vec!["diffuse_ratio"], "{:?}", out.findings);
        assert!(out.skipped.is_empty());
        // DHI without rows: neither rule has what it needs, and nothing is reported.
        let mut no_dhi = frames.clone();
        no_dhi[2] = empty(&frames[2]);
        assert_eq!(run(&no_dhi), CheckOutput::default());
    }

    #[test]
    fn bad_params_are_invalid() {
        let frames = site(0.4);
        for (params, message) in [
            (serde_json::json!({"sum_tolerance": -0.1}), "sum_tolerance must be"),
            (serde_json::json!({"sum_tolerance_low_sun": -1}), "sum_tolerance_low_sun must be"),
            (serde_json::json!({"diffuse_ratio_max": 0}), "diffuse_ratio_max must be"),
            (serde_json::json!({"diffuse_ratio_max_low_sun": -2}), "diffuse_ratio_max_low_sun must be"),
            (serde_json::json!({"min_irradiance": -5}), "min_irradiance must be"),
            (serde_json::json!({"min_irradiance": "low"}), "invalid type"),
            (serde_json::json!({"min_duration": "soon"}), "cannot parse duration"),
        ] {
            let err = check(&frames, params).unwrap_err();
            assert!(matches!(err, Error::InvalidParams { .. }) && err.to_string().contains(message), "{err}");
        }
    }
}
