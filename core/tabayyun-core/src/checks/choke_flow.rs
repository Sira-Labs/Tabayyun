//! `tby.choke_flow` — a well's choke and the flow it controls disagree (catalogue #40,
//! spec 077, research 05 §1).
//!
//! A `well` group may name the well's `choke` (opening, %) and the `flow` it controls
//! (gas-lift or production flow, at most one of each). On the aligned grid of the pair
//! (spec 008), with the group's shut-in windows (spec 073) left out, a bin is one of two
//! faults:
//!
//! - `choke_open_no_flow`: the choke opens above `open_at` (%) while |flow| is at or below
//!   `zero_flow`;
//! - `flow_while_closed`: the choke is at or below `closed_at` (%) while |flow| is above
//!   `zero_flow`.
//!
//! Opening between `closed_at` and `open_at` (throttled) is no verdict and ends a run, as a
//! bin without both values and a bin in a shut-in window do. Consecutive bins of one fault
//! for at least `min_duration` are one finding on the choke's series (`cross::runs`), with
//! the bin that violates the rule most as its worst. The shut-in mask of the group is built
//! here from the group's `state` member, the same windows the group's signals are masked
//! with: a well that is shut in by a downhole valve may keep its gas-lift choke open with no
//! flow.
//!
//! A well group without both a `choke` and a `flow` member is not judged: the check gives no
//! findings and never reports a skip.

use super::{duration_param, metric, CheckContext, CheckOutput};
use crate::align::align;
use crate::checks::ShutIn;
use crate::cross::{
    in_group, member_name as name, member_with_role, num, runs, well_params, with_group_params, CrossCheck,
    GroupKind, MemberRole, SeriesGroup, WELL_CHECK_ID,
};
use crate::error::{Error, Result};
use crate::finding::{Dimension, Finding, Severity};
use crate::frame::SeriesFrame;
use crate::time::{format_duration, format_utc, NS_PER_DAY};
use serde::{Deserialize, Serialize};
use std::collections::BTreeMap;

pub const ID: &str = "tby.choke_flow";

#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(default)]
pub struct ChokeFlow {
    /// Opening (%) above which the choke counts as open (spec 077).
    pub open_at: f64,
    /// Opening (%) at or below which the choke counts as closed.
    pub closed_at: f64,
    /// |flow| at or below which the flow counts as no flow.
    pub zero_flow: f64,
    /// Shortest episode; a shorter run of bins is not reported.
    pub min_duration: String,
    pub severity: Severity,
}

impl Default for ChokeFlow {
    fn default() -> Self {
        Self {
            open_at: 0.5,
            closed_at: 0.0,
            zero_flow: 0.0,
            min_duration: "1h".into(),
            severity: Severity::Medium,
        }
    }
}

/// The two faults of the rule.
#[derive(Debug, Clone, Copy, PartialEq, Eq, PartialOrd, Ord)]
enum Rule {
    ChokeOpenNoFlow,
    FlowWhileClosed,
}

impl Rule {
    fn as_str(self) -> &'static str {
        match self {
            Rule::ChokeOpenNoFlow => "choke_open_no_flow",
            Rule::FlowWhileClosed => "flow_while_closed",
        }
    }

    fn metric_name(self) -> &'static str {
        match self {
            Rule::ChokeOpenNoFlow => "choke_open_no_flow_samples",
            Rule::FlowWhileClosed => "flow_while_closed_samples",
        }
    }

    /// How far the bin violates the rule (larger is worse): the opening above the threshold,
    /// or the |flow| above zero.
    fn excess(self, choke: f64, flow: f64, p: &ChokeFlow) -> f64 {
        match self {
            Rule::ChokeOpenNoFlow => choke - p.open_at,
            Rule::FlowWhileClosed => flow.abs() - p.zero_flow,
        }
    }
}

/// One counted bin of the pair.
#[derive(Debug, Clone, Copy)]
struct Bin {
    ts: i64,
    choke: f64,
    flow: f64,
}

impl ChokeFlow {
    /// What the check refuses whatever the group: `open_at`, `closed_at` and `zero_flow`
    /// finite, `0` at most `closed_at` below `open_at`, `zero_flow` 0 or more, and
    /// `min_duration` empty (one bin) or a duration. Returns `min_duration` in ns.
    pub(crate) fn validate(&self) -> Result<i64> {
        let bad = |reason: String| Err(Error::InvalidParams { check: ID.into(), reason });
        if !self.closed_at.is_finite() || self.closed_at < 0.0 {
            return bad("closed_at must be a finite number of 0 or more".into());
        }
        if !self.open_at.is_finite() || self.open_at <= self.closed_at {
            return bad("open_at must be a finite number above closed_at".into());
        }
        if !self.zero_flow.is_finite() || self.zero_flow < 0.0 {
            return bad("zero_flow must be a finite number of 0 or more".into());
        }
        if self.min_duration.trim().is_empty() {
            return Ok(0);
        }
        duration_param(ID, "min_duration", &self.min_duration)
    }

    /// The fault of one bin with both values, or None when it is consistent or throttled.
    fn classify(choke: f64, flow: f64, p: &ChokeFlow) -> Option<Rule> {
        if choke > p.open_at && flow.abs() <= p.zero_flow {
            return Some(Rule::ChokeOpenNoFlow);
        }
        if choke <= p.closed_at && flow.abs() > p.zero_flow {
            return Some(Rule::FlowWhileClosed);
        }
        None
    }
}

impl CrossCheck for ChokeFlow {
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
        &[GroupKind::Well]
    }

    fn run(&self, frames: &[&SeriesFrame], group: &SeriesGroup, ctx: &CheckContext) -> Result<CheckOutput> {
        let p = with_group_params(self, ID, group)?;
        let min_duration = p.validate().map_err(in_group(group))?;
        let mut out = CheckOutput::default();
        let (Some(choke), Some(flow)) = (
            member_with_role(frames, group, MemberRole::Choke),
            member_with_role(frames, group, MemberRole::Flow),
        ) else {
            return Ok(out);
        };
        // The group's shut-in windows, from its `state` member: the same mask its signals get.
        let well = well_params(WELL_CHECK_ID, group)?;
        let mask = member_with_role(frames, group, MemberRole::State)
            .map(|state| ShutIn::from_state(state, well.state_max, well.hold_ns));
        // Normalised first: a sample repeated at one timestamp counts once in its bin's mean.
        let (c, _) = choke.normalized();
        let (f, _) = flow.normalized();
        let aligned = align(&[&c, &f], None);
        if aligned.grid_ns <= 0 || aligned.is_empty() {
            return Ok(out);
        }
        // The bins that count: both values finite and not shut in. A bin without both values,
        // or in a shut-in window, is absent and so ends a run.
        let mut bins: Vec<Bin> = Vec::new();
        for i in 0..aligned.len() {
            let (choke_value, flow_value) = (aligned.columns[0][i], aligned.columns[1][i]);
            if !(choke_value.is_finite() && flow_value.is_finite()) {
                continue;
            }
            if mask.as_ref().is_some_and(|m| m.contains(aligned.ts[i])) {
                continue;
            }
            bins.push(Bin { ts: aligned.ts[i], choke: choke_value, flow: flow_value });
        }
        if bins.is_empty() {
            return Ok(out);
        }
        let ts: Vec<i64> = bins.iter().map(|b| b.ts).collect();
        let partner = flow.meta.id.as_str();
        let mut counts: BTreeMap<(Rule, i64), usize> = BTreeMap::new();
        for rule in [Rule::ChokeOpenNoFlow, Rule::FlowWhileClosed] {
            let flagged: Vec<bool> =
                bins.iter().map(|b| ChokeFlow::classify(b.choke, b.flow, &p) == Some(rule)).collect();
            for b in bins.iter().zip(&flagged).filter(|(_, &f)| f).map(|(b, _)| b) {
                *counts.entry((rule, b.ts.div_euclid(NS_PER_DAY))).or_default() += 1;
            }
            for ep in runs(&ts, &flagged, aligned.grid_ns, min_duration) {
                let Some(worst) = ep.bins.iter().map(|&k| bins[k]).reduce(|a, b| {
                    if rule.excess(b.choke, b.flow, &p) > rule.excess(a.choke, a.flow, &p) {
                        b
                    } else {
                        a
                    }
                }) else {
                    continue;
                };
                let span = format!(
                    "for {} from {}",
                    format_duration(ep.window.duration()),
                    format_utc(ep.window.start)
                );
                let why = "a metering or tag-mapping fault";
                let summary = match rule {
                    Rule::ChokeOpenNoFlow => format!(
                        "{} reads {} while {} is open at {} % {span} — a choke open with no flow is {why}",
                        name(flow),
                        num(worst.flow),
                        name(choke),
                        num(worst.choke),
                    ),
                    Rule::FlowWhileClosed => format!(
                        "{} reads {} while {} is closed at {} % {span} — flow with the choke closed is {why}",
                        name(flow),
                        num(worst.flow),
                        name(choke),
                        num(worst.choke),
                    ),
                };
                let mut evidence = group.evidence_base();
                evidence.insert("partner".into(), partner.into());
                evidence.extend(
                    serde_json::json!({
                        "rule": rule.as_str(), "samples": ep.bins.len(),
                        "choke": worst.choke, "flow": worst.flow,
                        "open_at": p.open_at, "closed_at": p.closed_at, "zero_flow": p.zero_flow,
                        "worst_ts": worst.ts, "from": ep.window.start, "to": ep.window.end,
                    })
                    .as_object()
                    .cloned()
                    .unwrap_or_default(),
                );
                out.findings.push(Finding::new(
                    ID,
                    &choke.meta.id,
                    Dimension::Consistency,
                    p.severity,
                    ep.window,
                    ctx.window.overlap_fraction(&ep.window),
                    summary,
                    serde_json::Value::Object(evidence),
                ));
            }
        }
        for rule in [Rule::ChokeOpenNoFlow, Rule::FlowWhileClosed] {
            for ((_, day), count) in counts.iter().filter(|((r, _), _)| *r == rule) {
                out.metrics.push(metric(
                    ID,
                    choke,
                    rule.metric_name(),
                    day.saturating_mul(NS_PER_DAY),
                    *count as f64,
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
    use crate::time::NS_PER_MIN;

    const T0: i64 = 1_704_067_200 * 1_000_000_000; // 2024-01-01T00:00Z
    const STEP: i64 = 5 * NS_PER_MIN;
    const HOUR: i64 = 60 * 60 * 1_000_000_000;
    const HOURS: usize = 6;
    const N: usize = HOURS * 12;

    fn frame(id: &str, name: &str, values: Vec<f64>) -> SeriesFrame {
        let ts = (0..values.len() as i64).map(|i| T0 + i * STEP).collect();
        let mut meta = SeriesMeta::new(id);
        meta.name = Some(name.into());
        SeriesFrame::with_default_quality(meta, ts, values).unwrap()
    }

    fn group(params: serde_json::Value) -> SeriesGroup {
        SeriesGroup {
            id: "w1".into(),
            name: "Well 3W-1".into(),
            kind: GroupKind::Well,
            members: vec![
                GroupMember { series_id: "choke".into(), role: MemberRole::Choke },
                GroupMember { series_id: "flow".into(), role: MemberRole::Flow },
                GroupMember { series_id: "state".into(), role: MemberRole::State },
            ],
            params,
        }
    }

    fn state(values: Vec<f64>) -> SeriesFrame {
        frame("state", "DHSV", values)
    }

    fn run(choke: Vec<f64>, flow: Vec<f64>, st: Vec<f64>, params: serde_json::Value) -> Vec<Finding> {
        let (c, f, s) = (frame("choke", "ABER-CKGL", choke), frame("flow", "QGL", flow), state(st));
        let g = group(params);
        let ctx = CheckContext::from_frame(&c);
        ChokeFlow::default().run(&[&c, &f, &s], &g, &ctx).unwrap().findings
    }

    /// 6 h with the choke at `choke` and the flow at `flow`, all open on the state.
    fn steady(choke: f64, flow: f64) -> Vec<Finding> {
        run(vec![choke; N], vec![flow; N], vec![1.0; N], serde_json::Value::Null)
    }

    #[test]
    fn choke_open_with_zero_flow_is_one_finding() {
        let findings = steady(25.0, 0.0);
        assert_eq!(findings.len(), 1);
        let f = &findings[0];
        assert_eq!((f.check_id.as_str(), f.series_id.as_str()), (ID, "choke"));
        assert_eq!(f.dimension, Dimension::Consistency);
        assert_eq!(f.severity, Severity::Medium);
        let h = 60 * 60 * 1_000_000_000;
        assert_eq!((f.window.start, f.window.end), (T0, T0 + HOURS as i64 * h));
        assert!((f.score_impact - Severity::Medium.weight()).abs() < 1e-9);
        assert!(f.summary.contains("QGL reads 0 while ABER-CKGL is open at 25 %"), "{}", f.summary);
        assert!(!f.summary.contains("choke_open_no_flow"));
        let e = &f.evidence;
        assert_eq!(e["rule"], "choke_open_no_flow");
        assert_eq!(e["samples"], N);
        assert_eq!(e["choke"], 25.0);
        assert_eq!(e["flow"], 0.0);
        assert_eq!(e["partner"], "flow");
        assert_eq!(e["group_id"], "w1");
        assert_eq!(e["open_at"], 0.5);
        assert_eq!(e["closed_at"], 0.0);
        assert_eq!(e["zero_flow"], 0.0);
        assert_eq!(e["from"], T0);
        assert_eq!(e["to"], T0 + HOURS as i64 * h);
    }

    #[test]
    fn flow_while_the_choke_is_closed_is_one_finding() {
        let findings = steady(0.0, 120.0);
        assert_eq!(findings.len(), 1);
        let f = &findings[0];
        assert!(f.summary.contains("QGL reads 120 while ABER-CKGL is closed at 0 %"), "{}", f.summary);
        assert_eq!(f.evidence["rule"], "flow_while_closed");
        assert_eq!((f.evidence["choke"].as_f64(), f.evidence["flow"].as_f64()), (Some(0.0), Some(120.0)));
    }

    #[test]
    fn open_with_flow_and_closed_without_flow_are_consistent() {
        assert!(steady(25.0, 120.0).is_empty());
        assert!(steady(0.0, 0.0).is_empty());
    }

    #[test]
    fn a_throttled_opening_is_no_verdict_and_ends_a_run() {
        // 2 h flagged, 1 h at 0.25 % (between closed_at and open_at), 2 h flagged again.
        let (mut choke, mut flow) = (vec![25.0; N], vec![0.0; N]);
        for v in choke.iter_mut().skip(24).take(12) {
            *v = 0.25;
        }
        let findings = run(choke, flow.clone(), vec![1.0; N], serde_json::Value::Null);
        assert_eq!(findings.len(), 2);
        assert_eq!(findings[0].evidence["samples"], 24);
        assert_eq!(findings[0].window, crate::finding::Window::new(T0, T0 + 2 * HOUR));
        assert_eq!(findings[1].window.start, T0 + 3 * HOUR);
        // And the other way round: flow only while throttled is no fault either.
        flow = vec![120.0; N];
        assert!(run(vec![0.25; N], flow, vec![1.0; N], serde_json::Value::Null).is_empty());
    }

    #[test]
    fn a_run_shorter_than_min_duration_is_not_reported() {
        // 45 min of open choke without flow: below the default one hour.
        let mut choke = vec![0.0; N];
        for v in choke.iter_mut().take(9) {
            *v = 25.0;
        }
        assert!(run(choke, vec![0.0; N], vec![1.0; N], serde_json::Value::Null).is_empty());
        // With min_duration 30m it is a finding of 9 bins.
        let findings = run(
            vec![25.0; 9].into_iter().chain(vec![0.0; N - 9]).collect(),
            vec![0.0; N],
            vec![1.0; N],
            serde_json::json!({"min_duration": "30m"}),
        );
        assert_eq!(findings.len(), 1);
        assert_eq!(findings[0].evidence["samples"], 9);
    }

    #[test]
    fn a_shut_in_window_breaks_the_run_and_hides_its_bins() {
        // The choke is open without flow for 6 h; the well is shut in for 2 h in the middle
        // (the state is 0 there). Two findings of 2 h remain, none covering the shut-in.
        let mut st = vec![1.0; N];
        for v in st.iter_mut().skip(24).take(24) {
            *v = 0.0;
        }
        let findings = run(vec![25.0; N], vec![0.0; N], st, serde_json::Value::Null);
        assert_eq!(findings.len(), 2);
        assert_eq!(findings[0].evidence["samples"], 24);
        assert_eq!(findings[1].evidence["samples"], 24);
        assert_eq!(findings[1].window.start, T0 + 4 * HOUR);
        // Shut in for the whole window: nothing is judged.
        assert!(run(vec![25.0; N], vec![0.0; N], vec![0.0; N], serde_json::Value::Null).is_empty());
    }

    #[test]
    fn thresholds_are_inclusive_at_the_edge_and_group_params_override() {
        // The default open_at 0.5: 0.5 is not open, 0.51 is.
        assert!(steady(0.5, 0.0).is_empty());
        assert_eq!(steady(0.51, 0.0).len(), 1);
        // A flow of exactly zero_flow counts as no flow; above it the closed choke is a fault.
        let findings =
            run(vec![25.0; N], vec![0.01; N], vec![1.0; N], serde_json::json!({"zero_flow": 0.01}));
        assert_eq!(findings.len(), 1);
        assert_eq!(findings[0].evidence["rule"], "choke_open_no_flow");
        // The group's open_at 10 %: 5 % is throttled, 11 % is open.
        assert!(
            run(vec![5.0; N], vec![0.0; N], vec![1.0; N], serde_json::json!({"open_at": 10.0})).is_empty()
        );
        assert_eq!(
            run(vec![11.0; N], vec![0.0; N], vec![1.0; N], serde_json::json!({"open_at": 10.0})).len(),
            1
        );
    }

    #[test]
    fn the_worst_bin_and_the_daily_metric() {
        // 6 h open without flow; the opening peaks in the third hour.
        let mut choke = vec![25.0; N];
        for v in choke.iter_mut().skip(24).take(12) {
            *v = 80.0;
        }
        let (c, f, s) =
            (frame("choke", "ABER-CKGL", choke), frame("flow", "QGL", vec![0.0; N]), state(vec![1.0; N]));
        let ctx = CheckContext::from_frame(&c);
        let out = ChokeFlow::default().run(&[&c, &f, &s], &group(serde_json::Value::Null), &ctx).unwrap();
        assert_eq!(out.findings.len(), 1);
        assert_eq!(out.findings[0].evidence["choke"], 80.0);
        assert_eq!(out.findings[0].evidence["worst_ts"], T0 + 2 * HOUR);
        let m: Vec<_> = out.metrics.iter().collect();
        assert_eq!(m.len(), 1);
        assert_eq!((m[0].name.as_str(), m[0].ts, m[0].value), ("choke_open_no_flow_samples", T0, N as f64));
        assert_eq!(m[0].series_id, "choke");
    }

    #[test]
    fn two_faults_in_one_window_are_two_findings_in_time_order() {
        // 2 h open without flow, then 2 h flow with the choke closed, then 2 h consistent.
        let mut choke = vec![30.0; 24];
        choke.extend(vec![0.0; 24]);
        choke.extend(vec![30.0; 24]);
        let mut flow = vec![0.0; 24];
        flow.extend(vec![50.0; 24]);
        flow.extend(vec![50.0; 24]);
        let findings = run(choke, flow, vec![1.0; N], serde_json::Value::Null);
        assert_eq!(findings.len(), 2);
        assert_eq!(findings[0].evidence["rule"], "choke_open_no_flow");
        assert_eq!(findings[1].evidence["rule"], "flow_while_closed");
        assert!(findings[0].window.start < findings[1].window.start);
    }

    #[test]
    fn a_bin_without_a_value_ends_a_run() {
        let mut flow = vec![0.0; N];
        flow[24] = f64::NAN;
        let findings = run(vec![25.0; N], flow, vec![1.0; N], serde_json::Value::Null);
        assert_eq!(findings.len(), 2);
        assert_eq!(findings[0].evidence["samples"], 24);
        assert_eq!(findings[1].evidence["samples"], N - 25);
    }

    #[test]
    fn a_group_without_choke_or_flow_is_not_judged() {
        let c = frame("choke", "ABER-CKGL", vec![25.0; N]);
        let s = state(vec![1.0; N]);
        let g = SeriesGroup {
            id: "w2".into(),
            name: "Well 3W-2".into(),
            kind: GroupKind::Well,
            members: vec![
                GroupMember { series_id: "choke".into(), role: MemberRole::Choke },
                GroupMember { series_id: "state".into(), role: MemberRole::State },
            ],
            params: serde_json::Value::Null,
        };
        let ctx = CheckContext::from_frame(&c);
        let out = ChokeFlow::default().run(&[&c, &s], &g, &ctx).unwrap();
        assert!(out.findings.is_empty() && out.metrics.is_empty() && out.skipped.is_empty());
        // A flow without data is absent, as for every optional member.
        let f = frame("flow", "QGL", vec![]);
        let g = group(serde_json::Value::Null);
        let out = ChokeFlow::default().run(&[&c, &f, &s], &g, &ctx).unwrap();
        assert!(out.findings.is_empty() && out.skipped.is_empty());
    }

    #[test]
    fn bad_params_are_refused_naming_the_group() {
        let refuse = |params: serde_json::Value| {
            let c = frame("choke", "ABER-CKGL", vec![25.0; N]);
            let g = group(params);
            ChokeFlow::default()
                .run(
                    &[&c, &frame("flow", "QGL", vec![0.0; N]), &state(vec![1.0; N])],
                    &g,
                    &CheckContext::from_frame(&c),
                )
                .unwrap_err()
                .to_string()
        };
        for (params, message) in [
            (serde_json::json!({"closed_at": -1.0}), "closed_at must be a finite number of 0 or more"),
            (serde_json::json!({"open_at": 0.0}), "open_at must be a finite number above closed_at"),
            (serde_json::json!({"open_at": "10"}), "invalid type: string"),
            (serde_json::json!({"zero_flow": -0.1}), "zero_flow must be a finite number of 0 or more"),
            (serde_json::json!({"min_duration": "later"}), "min_duration: cannot parse duration"),
        ] {
            let err = refuse(params);
            assert!(err.contains("group w1") && err.contains(message), "{err}");
        }
    }
}
