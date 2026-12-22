//! `tby.timestamp_skew` — an RTU's clock runs ahead of or behind the other members of a
//! balance group (catalogue #41, spec 083, story S17-5).
//!
//! On the group's alignment grid, the first input of the balance is the reference (else the
//! first member). For every other member the clock offset is estimated from the values
//! (spec 083, `skew::estimate`): the offset `s` at which the member, interpolated at
//! `t + s`, correlates best with the reference. A member whose offset exceeds `tolerance` is
//! reported once for the evaluated window: a clock that runs ahead stamps its samples late,
//! so a balance closed on the aligned bins reads a phantom residual until the clock is set
//! (or the balance compensates it with `compensate_skew`, spec 083).
//!
//! A member that does not correlate with the reference (`correlation` below `min_correlation`)
//! is not judged: an offset estimated from unrelated signals is noise, not a clock.

use super::{duration_param, CheckContext, CheckOutput};
use crate::align::grid_for;
use crate::cross::{in_group, member_name as name, with_group_params, CrossCheck, GroupKind, SeriesGroup};
use crate::error::{Error, Result};
use crate::finding::{Dimension, Finding, Severity};
use crate::frame::SeriesFrame;
use crate::skew;
use crate::time::format_duration;
use serde::{Deserialize, Serialize};

pub const ID: &str = "tby.timestamp_skew";

#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(default)]
pub struct TimestampSkew {
    /// Largest clock offset that is not reported, e.g. `5s`; `0s` reports any offset.
    pub tolerance: String,
    /// Largest offset searched, e.g. `5m`.
    pub max_skew: String,
    /// Reference samples the correlation must rest on.
    pub min_points: usize,
    /// Correlation the member must reach with the reference at its best offset (0 to 1).
    pub min_correlation: f64,
    pub severity: Severity,
}

impl Default for TimestampSkew {
    fn default() -> Self {
        Self {
            tolerance: "5s".into(),
            max_skew: "5m".into(),
            min_points: 24,
            min_correlation: 0.5,
            severity: Severity::Medium,
        }
    }
}

/// The validated parameters of the check: `tolerance` and `max_skew` in ns.
pub(crate) struct Limits {
    tolerance_ns: i64,
    max_skew_ns: i64,
    min_points: usize,
}

impl TimestampSkew {
    pub(crate) fn validate(&self) -> Result<Limits> {
        let bad = |reason: String| Err(Error::InvalidParams { check: ID.into(), reason });
        let tolerance_ns = duration_param(ID, "tolerance", &self.tolerance)?;
        let max_skew_ns = duration_param(ID, "max_skew", &self.max_skew)?;
        if tolerance_ns < 0 {
            return bad("tolerance must be a duration of 0 or more".into());
        }
        if max_skew_ns <= 0 {
            return bad("max_skew must be a duration above 0".into());
        }
        if self.min_points < 3 {
            return bad("min_points must be at least 3".into());
        }
        if !(0.0..=1.0).contains(&self.min_correlation) {
            return bad("min_correlation must be between 0 and 1".into());
        }
        Ok(Limits { tolerance_ns, max_skew_ns, min_points: self.min_points })
    }
}

impl CrossCheck for TimestampSkew {
    fn id(&self) -> &'static str {
        ID
    }
    fn dimension(&self) -> Dimension {
        Dimension::Integrity
    }
    fn default_severity(&self) -> Severity {
        self.severity
    }
    fn kinds(&self) -> &'static [GroupKind] {
        &[GroupKind::Balance]
    }

    fn run(&self, frames: &[&SeriesFrame], group: &SeriesGroup, ctx: &CheckContext) -> Result<CheckOutput> {
        let p = with_group_params(self, ID, group)?;
        let lim = p.validate().map_err(in_group(group))?;
        let mut out = CheckOutput::default();
        if frames.len() < 2 {
            return Ok(out);
        }
        let Some(grid) = grid_for(frames, None).filter(|&g| g > 0) else {
            return Ok(out);
        };
        let ref_index = skew::reference_index(group).min(frames.len() - 1);
        let reference = frames[ref_index];
        for (j, member) in frames.iter().enumerate() {
            if j == ref_index {
                continue;
            }
            let Some(e) = skew::estimate(reference, member, grid, lim.max_skew_ns, lim.min_points) else {
                continue;
            };
            if e.correlation < p.min_correlation || e.offset_ns.abs() <= lim.tolerance_ns {
                continue;
            }
            let direction = if e.offset_ns > 0 { "ahead of" } else { "behind" };
            let summary = format!(
                "{} timestamps run {} {direction} {} (tolerance {}) — a clock offset between the RTUs \
                 skews every balance this group closes",
                name(member),
                format_duration(e.offset_ns.abs()),
                name(reference),
                format_duration(lim.tolerance_ns),
            );
            let mut evidence = group.evidence_base();
            evidence.insert("reference".into(), reference.meta.id.clone().into());
            evidence.extend(
                serde_json::json!({
                    "skew_ns": e.offset_ns,
                    "skew_seconds": skew::seconds(e.offset_ns),
                    "tolerance_ns": lim.tolerance_ns,
                    "max_skew_ns": lim.max_skew_ns,
                    "correlation": (e.correlation * 1000.0).round() / 1000.0,
                    "correlation_at_zero": (e.correlation_at_zero * 1000.0).round() / 1000.0,
                    "points": e.points,
                })
                .as_object()
                .cloned()
                .unwrap_or_default(),
            );
            out.findings.push(Finding::new(
                ID,
                &member.meta.id,
                Dimension::Integrity,
                p.severity,
                ctx.window,
                ctx.window.overlap_fraction(&ctx.window),
                summary,
                serde_json::Value::Object(evidence),
            ));
        }
        out.findings.sort_by_key(|f| f.window.start);
        Ok(out)
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::cross::GroupMember;
    use crate::cross::MemberRole;
    use crate::frame::SeriesMeta;
    use crate::synth::Rng;
    use crate::time::NS_PER_MIN;
    use serde_json::json;

    const T0: i64 = 1_704_067_200 * 1_000_000_000;
    const STEP: i64 = NS_PER_MIN;
    const N: usize = 3 * 1440;

    /// One-minute load swing (15-minute period), stamped on the schedule with the readings of
    /// `skew_s` seconds earlier (a clock running `skew_s` ahead).
    fn meter(id: &str, seed: u64, base: f64, skew_s: i64) -> SeriesFrame {
        let mut rng = Rng::new(seed);
        let ts: Vec<i64> = (0..N as i64).map(|i| T0 + i * STEP).collect();
        let values = (0..N)
            .map(|i| {
                let t = (T0 + i as i64 * STEP - skew_s * 1_000_000_000) as f64 / 1e9;
                let swing = 1.0 + 0.3 * (t * std::f64::consts::TAU / 900.0).sin();
                base * swing * (1.0 + 0.002 * rng.normal())
            })
            .collect();
        let mut meta = SeriesMeta::new(id);
        meta.name = Some(id.to_uppercase());
        meta.unit = Some("MW".into());
        SeriesFrame::with_default_quality(meta, ts, values).unwrap()
    }

    fn group(params: serde_json::Value) -> SeriesGroup {
        SeriesGroup {
            id: "g-ss".into(),
            name: "SS-North".into(),
            kind: GroupKind::Balance,
            members: vec![
                GroupMember { series_id: "in".into(), role: MemberRole::Input },
                GroupMember { series_id: "out".into(), role: MemberRole::Output },
            ],
            params,
        }
    }

    fn run(ins: &[&SeriesFrame], outs: &[&SeriesFrame], params: serde_json::Value) -> CheckOutput {
        let frames: Vec<&SeriesFrame> = ins.iter().chain(outs).copied().collect();
        let ctx = CheckContext::from_frame(frames[0]);
        TimestampSkew::default().run(&frames, &group(params), &ctx).unwrap()
    }

    #[test]
    fn aligned_members_are_silent() {
        let (i, o) = (meter("in", 1, 100.0, 0), meter("out", 2, 97.0, 0));
        let out = run(&[&i], &[&o], serde_json::Value::Null);
        assert!(out.findings.is_empty(), "{:?}", out.findings);
    }

    #[test]
    fn a_thirty_second_skew_is_reported_on_the_member() {
        let (i, o) = (meter("in", 1, 100.0, 0), meter("out", 2, 97.0, 30));
        let out = run(&[&i], &[&o], serde_json::Value::Null);
        assert_eq!(out.findings.len(), 1, "{:?}", out.findings);
        let f = &out.findings[0];
        assert_eq!(f.check_id, ID);
        assert_eq!(f.series_id, "out");
        assert_eq!(f.evidence["reference"], "in");
        assert!((f.evidence["skew_seconds"].as_f64().unwrap() - 30.0).abs() < 0.6, "{}", f.evidence);
        assert_eq!(f.evidence["tolerance_ns"], 5_000_000_000i64);
        assert!(f.evidence["correlation"].as_f64().unwrap() > 0.9);
        assert!(
            f.summary.starts_with("OUT timestamps run ") && f.summary.contains("ahead of IN (tolerance 5s)"),
            "{}",
            f.summary
        );
        assert!(f.summary.contains("a clock offset between the RTUs"), "{}", f.summary);
    }

    #[test]
    fn a_member_behind_reads_behind() {
        let (i, o) = (meter("in", 1, 100.0, 0), meter("out", 2, 97.0, -20));
        let out = run(&[&i], &[&o], serde_json::Value::Null);
        assert_eq!(out.findings.len(), 1, "{:?}", out.findings);
        let f = &out.findings[0];
        assert!((f.evidence["skew_seconds"].as_f64().unwrap() + 20.0).abs() <= 1.0, "{}", f.evidence);
        assert!(f.summary.contains("behind"), "{}", f.summary);
    }

    #[test]
    fn the_first_input_is_the_reference_even_when_an_output_is_declared_first() {
        let (i, o) = (meter("in", 1, 100.0, 0), meter("out", 2, 97.0, 30));
        let g = SeriesGroup {
            id: "g-ss".into(),
            name: "SS-North".into(),
            kind: GroupKind::Balance,
            members: vec![
                GroupMember { series_id: "out".into(), role: MemberRole::Output },
                GroupMember { series_id: "in".into(), role: MemberRole::Input },
            ],
            params: serde_json::Value::Null,
        };
        let ctx = CheckContext::from_frame(&i);
        let out = TimestampSkew::default().run(&[&o, &i], &g, &ctx).unwrap();
        assert_eq!(out.findings.len(), 1, "{:?}", out.findings);
        assert_eq!(out.findings[0].series_id, "out");
        assert_eq!(out.findings[0].evidence["reference"], "in");
        assert!(out.findings[0].summary.contains("ahead of IN"), "{}", out.findings[0].summary);
    }

    #[test]
    fn tolerance_and_group_params_are_honoured() {
        let (i, o) = (meter("in", 1, 100.0, 0), meter("out", 2, 97.0, 30));
        let out = run(&[&i], &[&o], json!({"tolerance": "45s"}));
        assert!(out.findings.is_empty(), "{:?}", out.findings);
        let out = run(&[&i], &[&o], json!({"tolerance": "5s", "severity": "high"}));
        assert_eq!(out.findings[0].severity, Severity::High);
        let out = run(&[&i], &[&o], json!({"max_skew": "20s"}));
        // A skew beyond the search range is reported at the range's edge, not at 30 s.
        assert_eq!(out.findings.len(), 1, "{:?}", out.findings);
        assert!((out.findings[0].evidence["skew_seconds"].as_f64().unwrap() - 20.0).abs() < 0.2);
        let out = run(&[&i], &[&o], json!({"min_correlation": 1.0}));
        assert!(
            out.findings.is_empty(),
            "a correlation below min_correlation is not judged: {:?}",
            out.findings
        );
    }

    #[test]
    fn unrelated_members_are_not_judged() {
        // A flat output has no correlation with the input: no offset can be estimated.
        let i = meter("in", 1, 100.0, 0);
        let flat =
            SeriesFrame::with_default_quality(SeriesMeta::new("out"), i.ts.clone(), vec![97.0; N]).unwrap();
        let out = run(&[&i], &[&flat], serde_json::Value::Null);
        assert!(out.findings.is_empty(), "{:?}", out.findings);
    }

    #[test]
    fn bad_params_are_invalid() {
        let (i, o) = (meter("in", 1, 100.0, 0), meter("out", 2, 97.0, 0));
        let frames = [&i, &o];
        let ctx = CheckContext::from_frame(&i);
        for (params, needle) in [
            (json!({"tolerance": "soon"}), "tolerance"),
            (json!({"max_skew": "0s"}), "max_skew"),
            (json!({"min_points": 2}), "min_points"),
            (json!({"min_correlation": 1.5}), "min_correlation"),
        ] {
            let err = TimestampSkew::default().run(&frames, &group(params), &ctx).unwrap_err();
            let msg = err.to_string();
            assert!(msg.contains(needle) && msg.contains("g-ss"), "{msg}");
        }
    }

    #[test]
    fn registry_runs_it_on_balance_groups_only() {
        use crate::registry::{CheckConfig, Registry};
        assert!(Registry::cross_builtin_ids().contains(&ID));
        Registry::validate(&[CheckConfig { id: ID.into(), params: serde_json::Value::Null, enabled: true }])
            .unwrap();
        assert_eq!(TimestampSkew::default().kinds(), &[GroupKind::Balance]);
        let mut g = group(serde_json::Value::Null);
        g.kind = GroupKind::Related;
        assert!(!TimestampSkew::default().kinds().contains(&g.kind));
        assert_eq!(TimestampSkew::default().dimension(), Dimension::Integrity);
        assert_eq!(TimestampSkew::default().default_severity(), Severity::Medium);
    }
}
