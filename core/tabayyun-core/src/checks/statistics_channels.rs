//! `tby.statistics_channels` — a signal's own statistics contradict the mean they summarise
//! (catalogue #37, spec 071, ADR-0028).
//!
//! The statistics rule of the wind catalogue (a 10-minute minimum above its mean, a standard
//! deviation below 0): a `statistics` group names the mean of a signal and the channels its
//! source records beside it, each a series of its own in the mean's unit — `min`, `max` and
//! `std`, at least one of them. On the aligned grid of the members (spec 008) a bin where the
//! mean and a channel have a value (usable, finite) is judged by one rule per channel:
//!
//! - `min_above_mean`: the minimum is above the mean by more than `tolerance` × |mean|;
//! - `max_below_mean`: the maximum is below the mean by more than `tolerance` × |mean|;
//! - `negative_std`: the standard deviation is at most −`tolerance` × |mean| (below zero
//!   beyond that allowance).
//!
//! Flagged bins of one rule that follow each other on the grid for at least `min_duration`
//! give a finding on the channel's series, with the bin that violates the relation most as
//! its worst. A bin on the right side of the relation, or without both values, ends a run
//! (`cross::runs`). Bin values are the grid's means like in every group check: a channel on
//! the mean's interval keeps its own values (one sample per bin).
//!
//! Every channel must carry the mean's unit, trimmed and compared without regard to case:
//! otherwise the check is skipped for the group, naming the member and its unit. A channel
//! without data is absent and its rule does not run; the mean is required.

use super::{duration_param, metric, CheckContext, CheckOutput};
use crate::align::align;
use crate::cross::{
    in_group, member_name as name, member_with_role, num, runs, with_group_params, CrossCheck, GroupKind,
    MemberRole, SeriesGroup,
};
use crate::error::{Error, Result};
use crate::finding::{Dimension, Finding, Severity};
use crate::frame::SeriesFrame;
use crate::time::{format_duration, format_utc, NS_PER_DAY};
use serde::{Deserialize, Serialize};
use std::collections::BTreeMap;

pub const ID: &str = "tby.statistics_channels";

#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(default)]
pub struct StatisticsChannels {
    /// Allowed violation of the relation, as a share of |mean| (spec 071).
    pub tolerance: f64,
    /// Shortest episode; empty: one bin.
    pub min_duration: String,
    pub severity: Severity,
}

impl Default for StatisticsChannels {
    fn default() -> Self {
        Self { tolerance: 0.001, min_duration: String::new(), severity: Severity::Medium }
    }
}

/// A statistics channel and the rule its values are judged by.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
enum Rule {
    MinAboveMean,
    MaxBelowMean,
    NegativeStd,
}

impl Rule {
    fn role(self) -> MemberRole {
        match self {
            Rule::MinAboveMean => MemberRole::Min,
            Rule::MaxBelowMean => MemberRole::Max,
            Rule::NegativeStd => MemberRole::Std,
        }
    }

    fn channel(self) -> &'static str {
        match self {
            Rule::MinAboveMean => "min",
            Rule::MaxBelowMean => "max",
            Rule::NegativeStd => "std",
        }
    }

    fn as_str(self) -> &'static str {
        match self {
            Rule::MinAboveMean => "min_above_mean",
            Rule::MaxBelowMean => "max_below_mean",
            Rule::NegativeStd => "negative_std",
        }
    }
}

/// One applicable bin of a rule: how far it violates the relation (at most 0: it passes).
#[derive(Debug, Clone, Copy)]
struct Bin {
    ts: i64,
    value: f64,
    mean: f64,
    excess: f64,
}

impl StatisticsChannels {
    /// What the check refuses whatever the group: the registry calls it when the check is
    /// built, so that such a configuration is not saved; `run` calls it again on the check's
    /// params with the group's on top. Returns `min_duration` in ns.
    pub(crate) fn validate(&self) -> Result<i64> {
        if !(self.tolerance.is_finite() && self.tolerance >= 0.0) {
            return Err(Error::InvalidParams {
                check: ID.into(),
                reason: "tolerance must be a number of 0 or more".into(),
            });
        }
        if self.min_duration.trim().is_empty() {
            return Ok(0);
        }
        duration_param(ID, "min_duration", &self.min_duration)
    }

    /// The excess of a bin: above 0 when the channel contradicts the mean beyond `allowance`.
    fn excess(rule: Rule, value: f64, mean: f64, allowance: f64) -> f64 {
        match rule {
            Rule::MinAboveMean => value - mean - allowance,
            Rule::MaxBelowMean => mean - value - allowance,
            Rule::NegativeStd => -(allowance) - value,
        }
    }
}

impl CrossCheck for StatisticsChannels {
    fn id(&self) -> &'static str {
        ID
    }
    fn dimension(&self) -> Dimension {
        Dimension::Plausibility
    }
    fn default_severity(&self) -> Severity {
        self.severity
    }
    fn kinds(&self) -> &'static [GroupKind] {
        &[GroupKind::Statistics]
    }

    fn run(&self, frames: &[&SeriesFrame], group: &SeriesGroup, ctx: &CheckContext) -> Result<CheckOutput> {
        let p = with_group_params(self, ID, group)?;
        let min_duration = p.validate().map_err(in_group(group))?;
        let mut out = CheckOutput::default();
        let Some(mean) = member_with_role(frames, group, MemberRole::Mean) else {
            return Ok(out);
        };
        // A channel counts when it has a row the alignment would use: one without data is
        // absent, and its rule does not run.
        let aligns =
            |f: &&SeriesFrame| f.values.iter().zip(&f.quality).any(|(v, q)| v.is_finite() && q.is_usable());
        let channels: Vec<(Rule, &SeriesFrame)> = [Rule::MinAboveMean, Rule::MaxBelowMean, Rule::NegativeStd]
            .into_iter()
            .filter_map(|rule| member_with_role(frames, group, rule.role()).filter(aligns).map(|f| (rule, f)))
            .collect();
        if channels.is_empty() {
            return Ok(out);
        }
        // Every channel must be in the mean's unit.
        let unit_of = |f: &SeriesFrame| {
            f.meta.unit.as_deref().map(str::trim).filter(|u| !u.is_empty()).map(str::to_string)
        };
        let Some(mean_unit) = unit_of(mean) else {
            out.skipped.push((ID.into(), format!("{} has no unit", name(mean))));
            return Ok(out);
        };
        for (_, channel) in &channels {
            let reason = match unit_of(channel) {
                Some(unit) if unit.eq_ignore_ascii_case(&mean_unit) => continue,
                Some(unit) => format!("{} is in {unit}, not {mean_unit}", name(channel)),
                None => format!("{} has no unit, not {mean_unit}", name(channel)),
            };
            out.skipped.push((ID.into(), reason));
            return Ok(out);
        }
        // Normalised first: a sample repeated at one timestamp counts once in its bin's mean.
        let members: Vec<SeriesFrame> =
            std::iter::once(mean).chain(channels.iter().map(|(_, f)| *f)).map(|f| f.normalized().0).collect();
        let aligned = align(&members.iter().collect::<Vec<_>>(), None);
        if aligned.grid_ns <= 0 {
            return Ok(out);
        }

        // Per UTC day on the channel's series: bins that violate its rule.
        let mut days: Vec<BTreeMap<i64, usize>> = vec![BTreeMap::new(); channels.len()];
        for (j, (rule, channel)) in channels.iter().enumerate() {
            let mut bins: Vec<Bin> = Vec::new();
            let mut per_day: BTreeMap<i64, usize> = BTreeMap::new();
            for i in 0..aligned.len() {
                let (m, v) = (aligned.columns[0][i], aligned.columns[j + 1][i]);
                if !(m.is_finite() && v.is_finite()) {
                    continue;
                }
                let allowance = p.tolerance * m.abs();
                let excess = StatisticsChannels::excess(*rule, v, m, allowance);
                let count = per_day.entry(aligned.ts[i].div_euclid(NS_PER_DAY)).or_default();
                if excess > 0.0 {
                    *count += 1;
                }
                bins.push(Bin { ts: aligned.ts[i], value: v, mean: m, excess });
            }
            days[j] = per_day;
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
                let pct = num(p.tolerance * 100.0);
                let summary = match rule {
                    Rule::MinAboveMean => format!(
                        "{} is above {} {span}: the interval minimum at {} is {} against a mean of {} \
                         (allowed {pct} % of the mean)",
                        name(channel),
                        name(mean),
                        format_utc(worst.ts),
                        num(worst.value),
                        num(worst.mean),
                    ),
                    Rule::MaxBelowMean => format!(
                        "{} is below {} {span}: the interval maximum at {} is {} against a mean of {} \
                         (allowed {pct} % of the mean)",
                        name(channel),
                        name(mean),
                        format_utc(worst.ts),
                        num(worst.value),
                        num(worst.mean),
                    ),
                    Rule::NegativeStd => format!(
                        "{} is negative {span}: the standard deviation at {} is {} against a mean of {} \
                         (allowed −{pct} % of the mean)",
                        name(channel),
                        format_utc(worst.ts),
                        num(worst.value),
                        num(worst.mean),
                    ),
                };
                let mut evidence = group.evidence_base();
                evidence.extend(
                    serde_json::json!({
                        "rule": rule.as_str(), "channel": rule.channel(), "samples": ep.bins.len(),
                        "worst_value": worst.value, "worst_mean": worst.mean,
                        "tolerance": p.tolerance, "worst_ts": worst.ts,
                        "from": ep.window.start, "to": ep.window.end,
                    })
                    .as_object()
                    .cloned()
                    .unwrap_or_default(),
                );
                out.findings.push(Finding::new(
                    ID,
                    &channel.meta.id,
                    Dimension::Plausibility,
                    p.severity,
                    ep.window,
                    ctx.window.overlap_fraction(&ep.window),
                    summary,
                    serde_json::Value::Object(evidence),
                ));
            }
        }
        for (j, (_, channel)) in channels.iter().enumerate() {
            for (day, count) in &days[j] {
                out.metrics.push(metric(
                    ID,
                    channel,
                    "implausible_samples",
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
    use crate::synth::Rng;
    use crate::time::NS_PER_MIN;

    const T0: i64 = 1_704_067_200 * 1_000_000_000; // 2024-01-01T00:00Z
    const STEP: i64 = 10 * NS_PER_MIN;
    const N: usize = 3 * 144;

    struct Signal {
        mean: SeriesFrame,
        min: SeriesFrame,
        max: SeriesFrame,
        std: SeriesFrame,
    }

    /// Three days of 10-minute wind speed (m/s) with its min, max and std channels.
    fn signal() -> Signal {
        let mut rng = Rng::new(71);
        let ts: Vec<i64> = (0..N as i64).map(|i| T0 + i * STEP).collect();
        let mean: Vec<f64> = (0..N).map(|i| 6.0 + 4.0 * (i as f64 / 37.0).sin() + rng.uniform()).collect();
        let min: Vec<f64> = mean.iter().map(|m| m - 0.8 - rng.uniform()).collect();
        let max: Vec<f64> = mean.iter().map(|m| m + 0.8 + rng.uniform()).collect();
        let std: Vec<f64> = mean.iter().map(|_| 0.2 + 0.2 * rng.uniform()).collect();
        let frame = |id: &str, name: &str, values| {
            let mut meta = SeriesMeta::new(id);
            meta.name = Some(name.into());
            meta.unit = Some("m/s".into());
            SeriesFrame::with_default_quality(meta, ts.clone(), values).unwrap()
        };
        Signal {
            mean: frame("ws", "WT 1 wind speed", mean),
            min: frame("ws-min", "WT 1 wind speed min", min),
            max: frame("ws-max", "WT 1 wind speed max", max),
            std: frame("ws-std", "WT 1 wind speed std", std),
        }
    }

    fn group(params: serde_json::Value) -> SeriesGroup {
        let member = |id: &str, role| GroupMember { series_id: id.into(), role };
        SeriesGroup {
            id: "ws-stats".into(),
            name: "WT 1 statistics".into(),
            kind: GroupKind::Statistics,
            members: vec![
                member("ws", MemberRole::Mean),
                member("ws-min", MemberRole::Min),
                member("ws-max", MemberRole::Max),
                member("ws-std", MemberRole::Std),
            ],
            params,
        }
    }

    fn run(s: &Signal, g: &SeriesGroup) -> CheckOutput {
        let frames: Vec<&SeriesFrame> = vec![&s.mean, &s.min, &s.max, &s.std];
        let ctx = CheckContext::from_frame(&s.mean);
        StatisticsChannels::default().run(&frames, g, &ctx).unwrap()
    }

    fn counts(s: &Signal, out: &CheckOutput, name: &str) -> Vec<f64> {
        let id = match name {
            "ws-min" => &s.min.meta.id,
            "ws-max" => &s.max.meta.id,
            _ => &s.std.meta.id,
        };
        out.metrics.iter().filter(|m| &m.series_id == id).map(|m| m.value).collect()
    }

    #[test]
    fn plausible_statistics_pass() {
        let s = signal();
        let out = run(&s, &group(serde_json::Value::Null));
        assert!(out.findings.is_empty(), "{:?}", out.findings);
        assert!(out.skipped.is_empty());
        assert_eq!(out.metrics.iter().filter(|m| m.name == "implausible_samples").count(), 9);
        assert!(out.metrics.iter().all(|m| m.value == 0.0));
        assert_eq!(out.metrics[0].ts, T0);
    }

    #[test]
    fn a_minimum_above_the_mean_is_one_episode_with_its_worst_bin() {
        let mut s = signal();
        // Half an hour in which the minimum is 1.0 m/s above the mean.
        for k in 100..103 {
            s.min.values[k] = s.mean.values[k] + 1.0;
        }
        let out = run(&s, &group(serde_json::Value::Null));
        let f: Vec<&Finding> = out.findings.iter().collect();
        assert_eq!(f.len(), 1, "{:?}", out.findings);
        assert_eq!(f[0].series_id, "ws-min");
        assert_eq!(f[0].evidence["rule"], serde_json::json!("min_above_mean"));
        assert_eq!(f[0].evidence["channel"], serde_json::json!("min"));
        assert_eq!(f[0].evidence["samples"], serde_json::json!(3));
        assert_eq!((f[0].window.start, f[0].window.end), (T0 + 100 * STEP, T0 + 103 * STEP));
        assert_eq!(f[0].evidence["group_id"], serde_json::json!("ws-stats"));
        let worst = (0..3).max_by(|a, b| {
            let d = |k: usize| 1.0 - 0.001 * s.mean.values[k];
            d(100 + *a).total_cmp(&d(100 + *b))
        });
        assert_eq!(f[0].evidence["worst_ts"], serde_json::json!(T0 + (100 + worst.unwrap()) as i64 * STEP));
        assert!(f[0].summary.contains("WT 1 wind speed min is above WT 1 wind speed"));
        // The day's metric counts the three bins on the min series only.
        let min_counts: Vec<f64> =
            out.metrics.iter().filter(|m| m.series_id == "ws-min").map(|m| m.value).collect();
        assert_eq!(min_counts, vec![3.0, 0.0, 0.0]);
        assert!(counts(&s, &out, "ws-max").iter().all(|v| *v == 0.0));
    }

    #[test]
    fn a_maximum_below_the_mean_and_a_negative_standard_deviation() {
        let mut s = signal();
        s.max.values[50] = s.mean.values[50] - 0.5;
        s.std.values[200] = -0.01;
        let out = run(&s, &group(serde_json::Value::Null));
        let rules: Vec<(&str, &serde_json::Value)> =
            out.findings.iter().map(|f| (f.series_id.as_str(), &f.evidence["rule"])).collect();
        assert_eq!(
            rules,
            vec![
                ("ws-max", &serde_json::json!("max_below_mean")),
                ("ws-std", &serde_json::json!("negative_std")),
            ]
        );
        assert!(out.findings[0].summary.contains("WT 1 wind speed max is below WT 1 wind speed"));
        assert!(out.findings[1].summary.contains("WT 1 wind speed std is negative"));
    }

    #[test]
    fn the_tolerance_is_a_share_of_the_mean_and_min_duration_drops_short_runs() {
        let mut s = signal();
        // 0.05 % of a 6 m/s mean is within the default 0.1 % tolerance: not flagged.
        s.min.values[10] = s.mean.values[10] + 0.0005 * s.mean.values[10].abs();
        assert!(run(&s, &group(serde_json::Value::Null)).findings.is_empty());
        // A tolerance of 0 flags the same bin.
        let out = run(&s, &group(serde_json::json!({"tolerance": 0.0})));
        assert_eq!(out.findings.len(), 1);
        assert_eq!(out.findings[0].evidence["rule"], serde_json::json!("min_above_mean"));
        // One bin is shorter than a 20-minute minimum; two following bins make it.
        for k in [20, 21] {
            s.max.values[k] = s.mean.values[k] - 0.5;
        }
        let out = run(&s, &group(serde_json::json!({"min_duration": "20m"})));
        assert_eq!(out.findings.len(), 1);
        assert_eq!(out.findings[0].evidence["samples"], serde_json::json!(2));
        let out = run(&s, &group(serde_json::json!({"min_duration": "30m"})));
        assert!(out.findings.is_empty());
    }

    #[test]
    fn a_channel_without_data_or_in_another_unit_skips_or_leaves_its_rule_out() {
        let mut s = signal();
        s.min.values[100] = s.mean.values[100] + 1.0;
        // An empty channel is optional: the other rules run and nothing is reported for it.
        let mut g = group(serde_json::Value::Null);
        g.members.pop(); // no std
        let frames: Vec<&SeriesFrame> = vec![&s.mean, &s.min, &s.max];
        let ctx = CheckContext::from_frame(&s.mean);
        let out = StatisticsChannels::default().run(&frames, &g, &ctx).unwrap();
        assert_eq!(out.findings.len(), 1);
        assert!(out.skipped.is_empty());
        // Another unit: the group is skipped with the member's name and unit.
        s.max.meta.unit = Some("km/h".into());
        let out = run(&s, &group(serde_json::Value::Null));
        assert!(out.findings.is_empty());
        assert_eq!(
            out.skipped,
            vec![(ID.to_string(), "WT 1 wind speed max is in km/h, not m/s".to_string())]
        );
        // No unit on the mean: skipped the same way.
        s.max.meta.unit = Some("m/s".into());
        s.mean.meta.unit = None;
        let out = run(&s, &group(serde_json::Value::Null));
        assert_eq!(out.skipped, vec![(ID.to_string(), "WT 1 wind speed has no unit".to_string())]);
    }

    #[test]
    fn a_group_needs_one_mean_and_takes_each_channel_once() {
        let bad = |members: Vec<GroupMember>, reason: &str| {
            let g = SeriesGroup {
                id: "g".into(),
                name: "G".into(),
                kind: GroupKind::Statistics,
                members,
                params: serde_json::Value::Null,
            };
            let err = g.validate().unwrap_err().to_string();
            assert!(err.contains(reason), "{err}");
        };
        let m = |id: &str, role| GroupMember { series_id: id.into(), role };
        bad(vec![m("a", MemberRole::Min), m("b", MemberRole::Max)], "exactly one mean");
        bad(vec![m("a", MemberRole::Mean), m("b", MemberRole::Mean)], "exactly one mean");
        bad(vec![m("a", MemberRole::Mean), m("b", MemberRole::Member)], "take roles `mean`, `min`");
        bad(
            vec![m("a", MemberRole::Mean), m("b", MemberRole::Min), m("c", MemberRole::Min)],
            "at most one min, one max and one std",
        );
        let ok = SeriesGroup {
            id: "g".into(),
            name: "G".into(),
            kind: GroupKind::Statistics,
            members: vec![m("a", MemberRole::Mean), m("b", MemberRole::Min)],
            params: serde_json::Value::Null,
        };
        ok.validate().unwrap();
        assert!(ok.is_optional(MemberRole::Min) && !ok.is_optional(MemberRole::Mean));
    }

    #[test]
    fn bad_parameters_are_refused() {
        let err = StatisticsChannels { tolerance: -0.1, ..Default::default() }.validate().unwrap_err();
        assert!(err.to_string().contains("tolerance must be"), "{err}");
        let err =
            StatisticsChannels { min_duration: "soon".into(), ..Default::default() }.validate().unwrap_err();
        assert!(err.to_string().contains("cannot parse duration"), "{err}");
        let g = group(serde_json::json!({"tolerance": "wide"}));
        let frames: Vec<&SeriesFrame> = Vec::new();
        let ctx = CheckContext::from_frame(&signal().mean);
        let err = StatisticsChannels::default().run(&frames, &g, &ctx).unwrap_err();
        assert!(err.to_string().contains("group ws-stats"), "{err}");
    }
}
