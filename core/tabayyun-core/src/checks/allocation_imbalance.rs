//! `tby.allocation_imbalance` — production allocation does not close within its contractual
//! tolerance (catalogue #41, spec 081).
//!
//! A `balance` group whose inputs are the allocated streams (wells, headers) and whose output
//! is the measured total (export meter, custody transfer). Per aligned bin (spec 008) where
//! every member has a value and Σin > 0, the imbalance share is r / Σin with
//! r = Σin − Σout, and the bin is flagged when |r / Σin| exceeds `tolerance` — the
//! contractual tolerance agreed for the allocation, in either direction. Unlike
//! `tby.balance_residual` the judgement carries no meter uncertainty and no expected-loss
//! band: a bias of 3 % at a 2 % contractual tolerance is a breach however precise the meters
//! are, and the same bias passes at 5 %. Runs shorter than `min_duration` are dropped and the
//! rest merge into episodes (`cross::episodes`).

use super::{duration_param, CheckContext, CheckOutput};
use crate::align::align;
use crate::cross::{episodes, num, with_group_params, CrossCheck, GroupKind, MemberRole, SeriesGroup};
use crate::error::{Error, Result};
use crate::finding::{Dimension, Finding, Metric, Severity};
use crate::frame::SeriesFrame;
use crate::time::{format_duration, NS_PER_DAY};
use serde::{Deserialize, Serialize};
use std::collections::BTreeMap;

pub const ID: &str = "tby.allocation_imbalance";

#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(default)]
pub struct AllocationImbalance {
    /// Allowed absolute imbalance share |Σin − Σout| / Σin as a fraction (0.02 is 2 %).
    pub tolerance: f64,
    /// A violation must last this long; shorter gaps between violations merge.
    pub min_duration: String,
    /// Alignment grid: `auto` (coarsest expected interval) or a duration.
    pub grid: String,
    pub severity: Severity,
}

impl Default for AllocationImbalance {
    fn default() -> Self {
        Self { tolerance: 0.02, min_duration: "1h".into(), grid: "auto".into(), severity: Severity::Medium }
    }
}

/// One judged bin: every member present and a positive input total.
struct Bin {
    ts: i64,
    /// (Σin − Σout) / Σin.
    share: f64,
    flagged: bool,
}

fn mean(xs: impl Iterator<Item = f64>) -> Option<f64> {
    let (sum, n) = xs.fold((0.0, 0usize), |(s, n), x| (s + x, n + 1));
    (n > 0).then(|| sum / n as f64)
}

impl AllocationImbalance {
    pub(crate) fn validate(&self) -> Result<()> {
        if !(self.tolerance.is_finite() && self.tolerance > 0.0) {
            return Err(Error::InvalidParams {
                check: ID.into(),
                reason: "tolerance must be a positive number".into(),
            });
        }
        duration_param(ID, "min_duration", &self.min_duration)?;
        if self.grid != "auto" {
            let grid = duration_param(ID, "grid", &self.grid)?;
            if grid <= 0 {
                return Err(Error::InvalidParams {
                    check: ID.into(),
                    reason: "grid must be positive".into(),
                });
            }
        }
        Ok(())
    }
}

impl CrossCheck for AllocationImbalance {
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
        &[GroupKind::Balance]
    }

    fn run(&self, frames: &[&SeriesFrame], group: &SeriesGroup, ctx: &CheckContext) -> Result<CheckOutput> {
        let p = with_group_params(self, ID, group)?;
        let invalid = |reason: String| Error::InvalidParams {
            check: ID.into(),
            reason: format!("group {}: {reason}", group.id),
        };
        p.validate().map_err(|e| match e {
            Error::InvalidParams { reason, .. } => invalid(reason),
            other => other,
        })?;
        let min_duration = duration_param(ID, "min_duration", &p.min_duration)?;
        let grid = if p.grid == "auto" { None } else { Some(duration_param(ID, "grid", &p.grid)?) };

        let mut out = CheckOutput::default();
        let m = frames.len();
        let sign: Vec<f64> =
            group.members.iter().map(|g| if g.role == MemberRole::Input { 1.0 } else { -1.0 }).collect();
        let first_input = sign.iter().position(|&s| s > 0.0).unwrap_or(0);
        let aligned = align(frames, grid);
        if aligned.is_empty() || m < 2 || sign.len() != m {
            return Ok(out);
        }

        let mut bins: Vec<Bin> = Vec::with_capacity(aligned.len());
        for i in 0..aligned.len() {
            let x: Vec<f64> = aligned.columns.iter().map(|c| c[i]).collect();
            if x.iter().any(|v| !v.is_finite()) {
                continue; // a balance with a member missing is not a balance
            }
            let sum_in: f64 = (0..m).filter(|&j| sign[j] > 0.0).map(|j| x[j]).sum();
            if sum_in <= 0.0 {
                continue; // without an allocated total there is no share to judge
            }
            let sum_out: f64 = (0..m).filter(|&j| sign[j] < 0.0).map(|j| x[j]).sum();
            let share = (sum_in - sum_out) / sum_in;
            bins.push(Bin { ts: aligned.ts[i], share, flagged: share.abs() > p.tolerance });
        }

        let target_ids: Vec<&str> = frames.iter().map(|f| f.meta.id.as_str()).collect();
        self.metrics(&bins, target_ids[first_input], &group.id, &mut out);

        let ts: Vec<i64> = bins.iter().map(|b| b.ts).collect();
        let flags: Vec<bool> = bins.iter().map(|b| b.flagged).collect();
        for ep in episodes(&ts, &flags, aligned.grid_ns, min_duration) {
            let ep_bins: Vec<&Bin> = ep.bins.iter().map(|&k| &bins[k]).collect();
            let share_mean = mean(ep_bins.iter().map(|b| b.share)).unwrap_or(0.0);
            let max_abs = ep_bins.iter().map(|b| b.share.abs()).fold(0.0_f64, f64::max);
            let over = share_mean >= 0.0;
            let dur = format_duration(ep.window.duration());
            let side = if over { "inputs exceed outputs" } else { "outputs exceed inputs" };
            let summary = format!(
                "Allocation {} does not close for {dur}: {side} by {} % (tolerance {} %)",
                group.name,
                num(share_mean.abs() * 100.0),
                num(p.tolerance * 100.0),
            );
            let ids = |side: f64| -> Vec<&str> {
                (0..m).filter(|&j| sign[j] == side).map(|j| target_ids[j]).collect()
            };
            let mut evidence = group.evidence_base();
            evidence.extend(
                serde_json::json!({
                    "inputs": ids(1.0), "outputs": ids(-1.0),
                    "tolerance": p.tolerance,
                    "imbalance_mean": share_mean, "max_abs_imbalance": max_abs,
                    "direction": if over { "inputs_exceed_outputs" } else { "outputs_exceed_inputs" },
                    "duration_ns": ep.window.duration(), "n_points": ep_bins.len(),
                })
                .as_object()
                .cloned()
                .unwrap_or_default(),
            );
            let fraction = ep.window.duration() as f64 / ctx.window.duration().max(1) as f64;
            out.findings.push(Finding::new(
                ID,
                target_ids[first_input],
                Dimension::Consistency,
                p.severity,
                ep.window,
                fraction,
                summary,
                serde_json::Value::Object(evidence),
            ));
        }
        Ok(out)
    }
}

impl AllocationImbalance {
    /// Per UTC day, the mean signed imbalance share on the first input, named after the group.
    fn metrics(&self, bins: &[Bin], series_id: &str, group_key: &str, out: &mut CheckOutput) {
        let mut days: BTreeMap<i64, Vec<f64>> = BTreeMap::new();
        for b in bins {
            let day = days.entry(b.ts.div_euclid(NS_PER_DAY).saturating_mul(NS_PER_DAY)).or_default();
            day.push(b.share);
        }
        for (start, shares) in days {
            if let Some(v) = mean(shares.into_iter()) {
                out.metrics.push(Metric {
                    check_id: ID.into(),
                    series_id: series_id.to_string(),
                    name: format!("imbalance_mean:{group_key}"),
                    ts: start,
                    value: v,
                });
            }
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::cross::GroupMember;
    use crate::frame::SeriesMeta;
    use crate::time::NS_PER_MIN;

    const T0: i64 = 1_704_067_200 * 1_000_000_000; // 2024-01-01T00:00Z
    const N: usize = 2 * 1440; // two days of minutes

    /// A steady stream: `seed` adds a tiny wobble so values are not bit-identical.
    fn stream(id: &str, seed: u64, base: f64, shift: impl Fn(usize) -> f64) -> SeriesFrame {
        let values = (0..N).map(|i| base + shift(i) + 0.0001 * ((i as u64 * seed) % 7) as f64).collect();
        let ts = (0..N as i64).map(|i| T0 + i * NS_PER_MIN).collect();
        let mut meta = SeriesMeta::new(id);
        meta.name = Some(id.to_uppercase());
        meta.unit = Some("m3/h".into());
        SeriesFrame::with_default_quality(meta, ts, values).unwrap()
    }

    fn group(params: serde_json::Value) -> SeriesGroup {
        SeriesGroup {
            id: "g-field".into(),
            name: "Field A".into(),
            kind: GroupKind::Balance,
            members: vec![
                GroupMember { series_id: "well-1".into(), role: MemberRole::Input },
                GroupMember { series_id: "well-2".into(), role: MemberRole::Input },
                GroupMember { series_id: "export".into(), role: MemberRole::Output },
            ],
            params,
        }
    }

    fn run(frames: &[&SeriesFrame], params: serde_json::Value) -> CheckOutput {
        let ctx = CheckContext::from_frame(frames[0]);
        AllocationImbalance::default().run(frames, &group(params), &ctx).unwrap()
    }

    #[test]
    fn three_percent_imbalance_flagged_at_two_percent_and_passes_at_five() {
        // Two wells of 50 m3/h each against an export meter reading 97: Σin = 100,
        // r = 3, 3 % imbalance for the whole window.
        let w1 = stream("well-1", 1, 50.0, |_| 0.0);
        let w2 = stream("well-2", 2, 50.0, |_| 0.0);
        let out = stream("export", 3, 97.0, |_| 0.0);
        let flagged = run(&[&w1, &w2, &out], serde_json::json!({}));
        assert_eq!(flagged.findings.len(), 1, "{:?}", flagged.findings);
        let f = &flagged.findings[0];
        assert_eq!(f.series_id, "well-1");
        assert_eq!(f.evidence["direction"], "inputs_exceed_outputs");
        assert!((f.evidence["imbalance_mean"].as_f64().unwrap() - 0.03).abs() < 0.001);
        assert!(f.summary.contains("inputs exceed outputs by 3 % (tolerance 2 %)"), "{}", f.summary);
        assert_eq!(f.window.duration(), N as i64 * NS_PER_MIN);
        // The same field at a 5 % contractual tolerance passes.
        let passed = run(&[&w1, &w2, &out], serde_json::json!({"tolerance": 0.05}));
        assert!(passed.findings.is_empty(), "{:?}", passed.findings);
        // Two metric points (two days) named after the group.
        assert_eq!(flagged.metrics.iter().filter(|m| m.name == "imbalance_mean:g-field").count(), 2);
    }

    #[test]
    fn outputs_exceeding_inputs_is_flagged_too() {
        let w1 = stream("well-1", 1, 50.0, |_| 0.0);
        let w2 = stream("well-2", 2, 50.0, |_| 0.0);
        let out = stream("export", 3, 104.0, |_| 0.0);
        let flagged = run(&[&w1, &w2, &out], serde_json::json!({"tolerance": 0.02}));
        assert_eq!(flagged.findings.len(), 1, "{:?}", flagged.findings);
        assert_eq!(flagged.findings[0].evidence["direction"], "outputs_exceed_inputs");
        assert!(flagged.findings[0].summary.contains("outputs exceed inputs by 4 %"));
    }

    #[test]
    fn short_glitch_ignored_and_close_episodes_merge() {
        // A six-hour drift of 3 % (60..420 minutes of the first day).
        let drift = |from: usize, to: usize| move |i: usize| if (from..to).contains(&i) { 3.0 } else { 0.0 };
        let w1 = stream("well-1", 1, 50.0, |_| 0.0);
        let w2 = stream("well-2", 2, 50.0, |_| 0.0);
        let export = |shift: &dyn Fn(usize) -> f64| stream("export", 3, 100.0, |i| -shift(i));
        // A 30-minute glitch stays below the 1 h minimum.
        let short = export(&drift(60, 90));
        assert!(run(&[&w1, &w2, &short], serde_json::json!({})).findings.is_empty());
        // Two two-hour breaches 30 minutes apart merge into one episode.
        let f = |i: usize| {
            if (60..180).contains(&i) || (210..330).contains(&i) {
                3.0
            } else {
                0.0
            }
        };
        let two = export(&f);
        let out = run(&[&w1, &w2, &two], serde_json::json!({}));
        assert_eq!(out.findings.len(), 1, "{:?}", out.findings);
        assert_eq!(out.findings[0].window.duration(), 270 * NS_PER_MIN);
    }

    #[test]
    fn missing_member_and_idle_input_skip_the_bin() {
        let w1 = stream("well-1", 1, 50.0, |_| 0.0);
        let mut w2 = stream("well-2", 2, 50.0, |_| 0.0);
        w2.values[600..660].fill(f64::NAN);
        let out = stream("export", 3, 100.0, |_| 0.0);
        assert!(run(&[&w1, &w2, &out], serde_json::json!({})).findings.is_empty());
        // A base reading far off while a member is missing is not an allocation imbalance.
        let mut w3 = stream("well-2", 2, 50.0, |_| 0.0);
        w3.values[600..660].fill(f64::NAN);
        let out_off = stream("export", 3, 100.0, |i| if (600..660).contains(&i) { 20.0 } else { 0.0 });
        assert!(run(&[&w1, &w3, &out_off], serde_json::json!({})).findings.is_empty());
        // Three days where both wells read zero: no input total, nothing to judge.
        let z1 = stream("well-1", 1, 0.0, |_| 0.0);
        let z2 = stream("well-2", 2, 0.0, |_| 0.0);
        let zout = stream("export", 3, 0.0, |_| 0.0);
        assert!(run(&[&z1, &z2, &zout], serde_json::json!({})).findings.is_empty());
    }

    #[test]
    fn bad_params_are_invalid() {
        let w1 = stream("well-1", 1, 50.0, |_| 0.0);
        let w2 = stream("well-2", 2, 50.0, |_| 0.0);
        let out = stream("export", 3, 97.0, |_| 0.0);
        let ctx = CheckContext::from_frame(&w1);
        for (params, message) in [
            (serde_json::json!({"tolerance": 0.0}), "tolerance must be a positive"),
            (serde_json::json!({"tolerance": -0.02}), "tolerance must be a positive"),
            (serde_json::json!({"grid": "0s"}), "grid must be positive"),
            (serde_json::json!({"min_duration": "soon"}), "cannot parse duration"),
            (serde_json::json!({"tolerance": "two"}), "invalid type"),
        ] {
            let err =
                AllocationImbalance::default().run(&[&w1, &w2, &out], &group(params), &ctx).unwrap_err();
            assert!(matches!(err, Error::InvalidParams { .. }) && err.to_string().contains(message), "{err}");
        }
    }

    #[test]
    fn registry_runs_it_on_balance_groups_only() {
        use crate::registry::{CheckConfig, Registry};
        let frames = vec![
            stream("well-1", 1, 50.0, |_| 0.0),
            stream("well-2", 2, 50.0, |_| 0.0),
            stream("export", 3, 97.0, |_| 0.0),
        ];
        let ctx = CheckContext::from_frame(&frames[0]);
        let configs = vec![CheckConfig { id: ID.into(), params: serde_json::Value::Null, enabled: true }];
        let make = |kind| SeriesGroup {
            id: "g".into(),
            name: "Field A".into(),
            kind,
            members: vec![
                GroupMember { series_id: "well-1".into(), role: MemberRole::Input },
                GroupMember { series_id: "well-2".into(), role: MemberRole::Input },
                GroupMember { series_id: "export".into(), role: MemberRole::Output },
            ],
            params: serde_json::Value::Null,
        };
        let out = Registry::run_multi(&configs, &frames, &BTreeMap::new(), &[make(GroupKind::Balance)], &ctx)
            .unwrap();
        assert_eq!(out.per_series["well-1"].findings.len(), 1);
        let related = SeriesGroup {
            id: "g".into(),
            name: "Field A".into(),
            kind: GroupKind::Related,
            members: frames
                .iter()
                .map(|f| GroupMember { series_id: f.meta.id.clone(), role: MemberRole::Member })
                .collect(),
            params: serde_json::Value::Null,
        };
        let out = Registry::run_multi(&configs, &frames, &BTreeMap::new(), &[related], &ctx).unwrap();
        assert!(out.per_series["well-1"].findings.is_empty());
        assert!(Registry::default_multi_configs().iter().any(|c| c.id == ID));
    }
}
