//! `tby.well_test_vs_mpfm` — a well test and a multiphase flow meter do not agree within
//! their contractual tolerance (catalogue #42, spec 081).
//!
//! A `redundant` group whose members are two measurements of the same rate: a well test
//! (test separator, tank gauge) and the well's multiphase flow meter (MPFM), or any pair a
//! contract holds to a percentage. Per aligned bin (spec 008) where at least two members have
//! a value, each member is compared with the mean of the *other* present members, relative to
//! that mean: d_j = |x_j − ref_j| / |ref_j| with ref_j = mean of the others (a pair compares
//! each reading with the other one). The bin is flagged when the largest deviation exceeds
//! `tolerance_pct`; the member that exceeds it alone (three or more members) is the bin's
//! suspect, a pair names none. Bins whose mean magnitude is below `min_rate` are not judged
//! (a shut-in well cannot be compared relatively). Runs shorter than `min_duration` are
//! dropped and the rest merge into episodes (`cross::episodes`); each episode is one finding
//! on the member that was the suspect in at least 80 % of its bins, else on the first member
//! with `suspect` null.
//!
//! Unlike `tby.redundant_disagreement` the tolerance is the contractual percentage, not a
//! learned spread, so the same check covers an agreement clause from the first sample on.

use super::{duration_param, CheckContext, CheckOutput};
use crate::align::align;
use crate::cross::{
    episodes, member_name as name, num, with_group_params, CrossCheck, GroupKind, SeriesGroup,
};
use crate::error::{Error, Result};
use crate::finding::{Dimension, Finding, Metric, Severity};
use crate::frame::SeriesFrame;
use crate::time::{format_duration, NS_PER_DAY};
use serde::{Deserialize, Serialize};

pub const ID: &str = "tby.well_test_vs_mpfm";
/// Share of an episode's bins in which one member must be the suspect to be named.
const SUSPECT_SHARE: f64 = 0.8;

#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(default)]
pub struct WellTestVsMpfm {
    /// Allowed relative deviation of a member from the mean of the others, in percent.
    pub tolerance_pct: f64,
    /// Bins whose mean magnitude is below this value are not judged (a shut-in well).
    pub min_rate: f64,
    /// A disagreement must last this long; shorter gaps between disagreements merge.
    pub min_duration: String,
    /// Alignment grid: `auto` (coarsest expected interval) or a duration.
    pub grid: String,
    pub severity: Severity,
}

impl Default for WellTestVsMpfm {
    fn default() -> Self {
        Self {
            tolerance_pct: 5.0,
            min_rate: 0.0,
            min_duration: "1h".into(),
            grid: "auto".into(),
            severity: Severity::Medium,
        }
    }
}

/// Per bin: each member's relative deviation from the mean of the others (NaN when absent or
/// undefined), the sign of every member's deviation and the bin's suspect.
struct Bin {
    ts: i64,
    /// Relative deviation per member (fraction: 0.03 is 3 %).
    deviations: Vec<f64>,
    /// Sign of each member's deviation: +1 above the others, −1 below (NaN: undefined).
    signed: Vec<f64>,
    disagrees: bool,
    suspect: Option<usize>,
}

impl WellTestVsMpfm {
    pub(crate) fn validate(&self) -> Result<()> {
        if !(self.tolerance_pct.is_finite() && self.tolerance_pct > 0.0) {
            return Err(Error::InvalidParams {
                check: ID.into(),
                reason: "tolerance_pct must be a positive number".into(),
            });
        }
        if !(self.min_rate.is_finite() && self.min_rate >= 0.0) {
            return Err(Error::InvalidParams {
                check: ID.into(),
                reason: "min_rate must be a non-negative number".into(),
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

impl CrossCheck for WellTestVsMpfm {
    fn id(&self) -> &'static str {
        ID
    }
    fn dimension(&self) -> Dimension {
        Dimension::Accuracy
    }
    fn default_severity(&self) -> Severity {
        self.severity
    }
    fn kinds(&self) -> &'static [GroupKind] {
        &[GroupKind::Redundant]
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
        let aligned = align(frames, grid);
        if aligned.is_empty() || m < 2 {
            return Ok(out);
        }
        let tolerance = p.tolerance_pct / 100.0;

        let mut bins: Vec<Bin> = Vec::with_capacity(aligned.len());
        for i in 0..aligned.len() {
            let values: Vec<f64> = aligned.columns.iter().map(|c| c[i]).collect();
            let present: Vec<usize> = (0..m).filter(|&j| values[j].is_finite()).collect();
            if present.len() < 2 {
                continue; // a single member cannot disagree with anyone
            }
            let mean_all = present.iter().map(|&j| values[j]).sum::<f64>() / present.len() as f64;
            if mean_all.abs() < p.min_rate || mean_all == 0.0 {
                continue; // a shut-in well has no rate to compare relatively
            }
            let mut deviations = vec![f64::NAN; m];
            let mut signed = vec![f64::NAN; m];
            for &j in &present {
                let sum_others: f64 = present.iter().filter(|&&o| o != j).map(|&o| values[o]).sum();
                let ref_j = sum_others / (present.len() - 1) as f64;
                if ref_j == 0.0 {
                    continue; // relative to zero the deviation is undefined
                }
                let rel = (values[j] - ref_j) / ref_j.abs();
                deviations[j] = rel.abs();
                signed[j] = rel.signum();
            }
            let defined: Vec<usize> =
                present.iter().copied().filter(|&j| deviations[j].is_finite()).collect();
            if defined.is_empty() {
                continue;
            }
            let exceeding: Vec<usize> =
                defined.iter().copied().filter(|&j| deviations[j] > tolerance).collect();
            let disagree = !exceeding.is_empty();
            bins.push(Bin {
                ts: aligned.ts[i],
                deviations,
                signed,
                disagrees: disagree,
                suspect: (present.len() >= 3 && exceeding.len() == 1).then(|| exceeding[0]),
            });
        }

        self.metrics(frames, &bins, &group.id, &mut out);

        let ts: Vec<i64> = bins.iter().map(|b| b.ts).collect();
        let flags: Vec<bool> = bins.iter().map(|b| b.disagrees).collect();
        for ep in episodes(&ts, &flags, aligned.grid_ns, min_duration) {
            let idx = &ep.bins;
            let mut counts = vec![0usize; m];
            for &k in idx {
                if let Some(j) = bins[k].suspect {
                    counts[j] += 1;
                }
            }
            let suspect = (0..m).find(|&j| counts[j] as f64 >= SUSPECT_SHARE * idx.len() as f64);
            // The reported member: the suspect, else the member with the largest mean deviation.
            let mean_dev = |j: usize| -> Option<f64> {
                let devs: Vec<f64> =
                    idx.iter().map(|&k| bins[k].deviations[j]).filter(|d| d.is_finite()).collect();
                (!devs.is_empty()).then(|| devs.iter().sum::<f64>() / devs.len() as f64)
            };
            let reported = suspect.or_else(|| {
                (0..m)
                    .filter(|&j| mean_dev(j).is_some())
                    .max_by(|&a, &b| mean_dev(a).unwrap().total_cmp(&mean_dev(b).unwrap()))
            });
            let devs: Vec<f64> = match reported {
                Some(j) => idx.iter().map(|&k| bins[k].deviations[j]).filter(|d| d.is_finite()).collect(),
                None => Vec::new(),
            };
            let max_dev = devs.iter().fold(0.0_f64, |a, &d| a.max(d));
            let mean_deviation =
                if devs.is_empty() { 0.0 } else { devs.iter().sum::<f64>() / devs.len() as f64 };
            let signs: Vec<f64> = match reported {
                Some(j) => idx.iter().map(|&k| bins[k].signed[j]).filter(|d| d.is_finite()).collect(),
                None => Vec::new(),
            };
            let signed_mean =
                if signs.is_empty() { 0.0 } else { signs.iter().sum::<f64>() / signs.len() as f64 };
            let direction = if signed_mean >= 0.0 { "above" } else { "below" };

            let w = ep.window;
            let dur = format_duration(w.duration());
            let tol_txt = num(p.tolerance_pct);
            let summary = match suspect {
                Some(j) => format!(
                    "{} reads up to {} % {} the other member{} for {dur} (tolerance {tol_txt} %)",
                    name(frames[j]),
                    num(max_dev * 100.0),
                    direction,
                    if m == 2 { "" } else { "s" },
                ),
                None if m == 2 => format!(
                    "{} and {} differ by up to {} % for {dur} (tolerance {tol_txt} %); cannot tell which is off",
                    name(frames[0]),
                    name(frames[1]),
                    num(max_dev * 100.0),
                ),
                None => format!(
                    "{} differ by up to {} % for {dur} (tolerance {tol_txt} %); no single member stands out",
                    frames.iter().map(|f| name(f)).collect::<Vec<_>>().join("/"),
                    num(max_dev * 100.0),
                ),
            };
            let mut evidence = group.evidence_base();
            evidence.extend(
                serde_json::json!({
                    "suspect": suspect.map(|j| frames[j].meta.id.clone()),
                    "tolerance_pct": p.tolerance_pct, "min_rate": p.min_rate,
                    "max_deviation_pct": max_dev * 100.0, "mean_deviation_pct": mean_deviation * 100.0,
                    "direction": direction,
                    "duration_ns": w.duration(), "n_points": idx.len(),
                })
                .as_object()
                .cloned()
                .unwrap_or_default(),
            );
            let fraction = w.duration() as f64 / ctx.window.duration().max(1) as f64;
            out.findings.push(Finding::new(
                ID,
                &frames[suspect.unwrap_or(0)].meta.id,
                Dimension::Accuracy,
                p.severity,
                w,
                fraction,
                summary,
                serde_json::Value::Object(evidence),
            ));
        }
        Ok(out)
    }
}

impl WellTestVsMpfm {
    /// Per member and UTC day, the largest relative deviation (percent), named after the group.
    fn metrics(&self, frames: &[&SeriesFrame], bins: &[Bin], group_key: &str, out: &mut CheckOutput) {
        let name = format!("max_deviation_pct:{group_key}");
        for (j, f) in frames.iter().enumerate() {
            let mut day: Option<(i64, f64)> = None;
            let flush = |d: Option<(i64, f64)>, out: &mut CheckOutput| {
                if let Some((start, v)) = d {
                    out.metrics.push(Metric {
                        check_id: ID.into(),
                        series_id: f.meta.id.clone(),
                        name: name.clone(),
                        ts: start,
                        value: v * 100.0,
                    });
                }
            };
            for b in bins {
                let d = b.deviations[j];
                if !d.is_finite() {
                    continue;
                }
                let start = b.ts.div_euclid(NS_PER_DAY).saturating_mul(NS_PER_DAY);
                match day {
                    Some((s, v)) if s == start => day = Some((s, v.max(d))),
                    _ => {
                        flush(day, out);
                        day = Some((start, d));
                    }
                }
            }
            flush(day, out);
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::cross::{GroupMember, MemberRole};
    use crate::frame::SeriesMeta;
    use crate::time::NS_PER_MIN;

    const T0: i64 = 1_704_067_200 * 1_000_000_000; // 2024-01-01T00:00Z
    const N: usize = 2 * 1440; // two days of minutes

    fn meter(id: &str, seed: u64, base: f64, shift: impl Fn(usize) -> f64) -> SeriesFrame {
        let values = (0..N).map(|i| base + shift(i) + 0.0001 * ((i as u64 * seed) % 5) as f64).collect();
        let ts = (0..N as i64).map(|i| T0 + i * NS_PER_MIN).collect();
        let mut meta = SeriesMeta::new(id);
        meta.name = Some(id.to_uppercase());
        meta.unit = Some("bbl/d".into());
        SeriesFrame::with_default_quality(meta, ts, values).unwrap()
    }

    fn group(params: serde_json::Value) -> SeriesGroup {
        SeriesGroup {
            id: "g-wt".into(),
            name: "Well 7".into(),
            kind: GroupKind::Redundant,
            members: vec![
                GroupMember { series_id: "wt-7".into(), role: MemberRole::Member },
                GroupMember { series_id: "mpfm-7".into(), role: MemberRole::Member },
            ],
            params,
        }
    }

    fn run(frames: &[&SeriesFrame], params: serde_json::Value) -> CheckOutput {
        let ctx = CheckContext::from_frame(frames[0]);
        WellTestVsMpfm::default().run(frames, &group(params), &ctx).unwrap()
    }

    /// Minutes `[from, to)` of the first day, in percent of `base` (negative: below).
    fn during(from: usize, to: usize, base: f64, pct: f64) -> impl Fn(usize) -> f64 {
        move |i| if (from..to).contains(&i) { base * pct / 100.0 } else { 0.0 }
    }

    #[test]
    fn three_percent_difference_flagged_at_two_and_passes_at_five() {
        // A well test 3 % above the MPFM for the whole window: 100 vs 103 bbl/d.
        let mpfm = meter("mpfm-7", 1, 100.0, |_| 0.0);
        let test = meter("wt-7", 2, 100.0, |_| 3.0);
        let flagged = run(&[&test, &mpfm], serde_json::json!({"tolerance_pct": 2.0}));
        assert_eq!(flagged.findings.len(), 1, "{:?}", flagged.findings);
        let f = &flagged.findings[0];
        assert_eq!(f.series_id, "wt-7");
        assert!(f.evidence["suspect"].is_null());
        assert!((f.evidence["max_deviation_pct"].as_f64().unwrap() - 3.0).abs() < 0.1);
        assert!(f.summary.contains("differ by up to 3 %"), "{}", f.summary);
        assert!(f.summary.contains("(tolerance 2 %)"), "{}", f.summary);
        assert_eq!(f.window.duration(), N as i64 * NS_PER_MIN);
        // At the 5 % contractual tolerance the same difference passes.
        assert!(run(&[&test, &mpfm], serde_json::json!({"tolerance_pct": 5.0})).findings.is_empty());
        // One metric point per member and day, in percent.
        assert_eq!(flagged.metrics.iter().filter(|m| m.name == "max_deviation_pct:g-wt").count(), 4);
    }

    #[test]
    fn three_members_name_the_one_that_leaves_the_band() {
        let a = meter("wt-7", 1, 100.0, |_| 0.0);
        let b = meter("mpfm-7", 2, 100.0, |_| 0.0);
        let c = meter("mpfm-7b", 3, 100.0, during(600, 960, 100.0, 8.0)); // +8 % for 6 h
        let group_n = |frames: &[&SeriesFrame]| SeriesGroup {
            id: "g-wt".into(),
            name: "Well 7".into(),
            kind: GroupKind::Redundant,
            members: frames
                .iter()
                .map(|f| GroupMember { series_id: f.meta.id.clone(), role: MemberRole::Member })
                .collect(),
            params: serde_json::json!({"tolerance_pct": 5.0}),
        };
        let ctx = CheckContext::from_frame(&a);
        let out = WellTestVsMpfm::default().run(&[&a, &b, &c], &group_n(&[&a, &b, &c]), &ctx).unwrap();
        assert_eq!(out.findings.len(), 1, "{:?}", out.findings);
        assert_eq!(out.findings[0].series_id, "mpfm-7b");
        assert_eq!(out.findings[0].evidence["suspect"], "mpfm-7b");
        assert_eq!(out.findings[0].evidence["direction"], "above");
        assert_eq!(
            (out.findings[0].window.start, out.findings[0].window.end),
            (T0 + 600 * NS_PER_MIN, T0 + 960 * NS_PER_MIN)
        );
    }

    #[test]
    fn short_blip_ignored_and_close_episodes_merge() {
        let mpfm = meter("mpfm-7", 1, 100.0, |_| 0.0);
        // A 30-minute glitch stays below the 1 h minimum.
        let short = meter("wt-7", 2, 100.0, during(60, 90, 100.0, 6.0));
        assert!(run(&[&short, &mpfm], serde_json::json!({})).findings.is_empty());
        // Two two-hour disagreements 20 minutes apart merge into one episode.
        let two = meter("wt-7", 2, 100.0, |i| {
            if (60..180).contains(&i) || (200..320).contains(&i) {
                6.0
            } else {
                0.0
            }
        });
        let out = run(&[&two, &mpfm], serde_json::json!({}));
        assert_eq!(out.findings.len(), 1, "{:?}", out.findings);
        assert_eq!(out.findings[0].window.duration(), 260 * NS_PER_MIN);
    }

    #[test]
    fn direction_follows_the_reported_member() {
        // A leaves the band above for two hours and below for two hours, then B for one hour:
        // A is the suspect (4 of 5 hours) and its own signs average above, though the worst
        // member of the last hour (B) reads below.
        let n = 300;
        let ts: Vec<i64> = (0..n as i64).map(|i| T0 + i * NS_PER_MIN).collect();
        let mk = |id: &str, shift: &dyn Fn(usize) -> f64| -> SeriesFrame {
            let values = (0..n).map(shift).collect();
            SeriesFrame::with_default_quality(SeriesMeta::new(id), ts.clone(), values).unwrap()
        };
        let a = mk("a", &|i| {
            if i < 120 {
                108.0
            } else if i < 240 {
                92.0
            } else {
                100.0
            }
        });
        let b = mk("b", &|i| if i >= 240 { 60.0 } else { 100.0 });
        let c = mk("c", &|_| 100.0);
        let group = SeriesGroup {
            id: "g-wt".into(),
            name: "Well 7".into(),
            kind: GroupKind::Redundant,
            members: ["a", "b", "c"]
                .iter()
                .map(|s| GroupMember { series_id: s.to_string(), role: MemberRole::Member })
                .collect(),
            params: serde_json::json!({"tolerance_pct": 5.0}),
        };
        let ctx = CheckContext::from_frame(&a);
        let out = WellTestVsMpfm::default().run(&[&a, &b, &c], &group, &ctx).unwrap();
        assert_eq!(out.findings.len(), 1, "{:?}", out.findings);
        let f = &out.findings[0];
        assert_eq!(f.series_id, "a");
        assert_eq!(f.evidence["suspect"], "a");
        assert_eq!(f.evidence["direction"], "above", "{}", f.summary);
        assert!(f.summary.contains("a reads up to 25 % above the other members"), "{}", f.summary);
    }

    #[test]
    fn a_pair_without_a_suspect_attaches_to_the_first_member() {
        // The pair's second member (the well test) is the one that deviates most, but with no
        // suspect the finding goes to the first member and the evidence still describes the
        // reported (largest) member.
        let mpfm = meter("mpfm-7", 1, 100.0, |_| 0.0);
        let test = meter("wt-7", 2, 100.0, |_| 6.0);
        let group = SeriesGroup {
            id: "g-wt".into(),
            name: "Well 7".into(),
            kind: GroupKind::Redundant,
            members: vec![
                GroupMember { series_id: "mpfm-7".into(), role: MemberRole::Member },
                GroupMember { series_id: "wt-7".into(), role: MemberRole::Member },
            ],
            params: serde_json::json!({"tolerance_pct": 2.0}),
        };
        let ctx = CheckContext::from_frame(&mpfm);
        let out = WellTestVsMpfm::default().run(&[&mpfm, &test], &group, &ctx).unwrap();
        assert_eq!(out.findings.len(), 1, "{:?}", out.findings);
        let f = &out.findings[0];
        assert_eq!(f.series_id, "mpfm-7");
        assert!(f.evidence["suspect"].is_null());
        assert!((f.evidence["max_deviation_pct"].as_f64().unwrap() - 6.0).abs() < 0.1);
        assert_eq!(f.evidence["direction"], "above");
    }

    #[test]
    fn idle_well_below_min_rate_is_not_judged() {
        // A shut-in well: both read zero for the first day, then 100 vs 104 bbl/d.
        let off = |i: usize| if i >= 1440 { 100.0 } else { 0.0 };
        let mpfm = meter("mpfm-7", 1, 0.0, off);
        let test = meter("wt-7", 2, 0.0, |i| if i >= 1440 { 104.0 } else { 0.0 });
        let out = run(&[&test, &mpfm], serde_json::json!({"tolerance_pct": 2.0, "min_rate": 1.0}));
        assert_eq!(out.findings.len(), 1, "{:?}", out.findings);
        assert!(out.findings[0].window.start >= T0 + 1440 * NS_PER_MIN, "{:?}", out.findings[0].window);
        // With a min_rate above the readings nothing is judged.
        assert!(run(&[&test, &mpfm], serde_json::json!({"min_rate": 1000.0})).findings.is_empty());
    }

    #[test]
    fn bad_params_are_invalid() {
        let a = meter("wt-7", 1, 100.0, |_| 0.0);
        let b = meter("mpfm-7", 2, 100.0, |_| 0.0);
        let ctx = CheckContext::from_frame(&a);
        for (params, message) in [
            (serde_json::json!({"tolerance_pct": 0.0}), "tolerance_pct must be a positive"),
            (serde_json::json!({"tolerance_pct": -5.0}), "tolerance_pct must be a positive"),
            (serde_json::json!({"min_rate": -1.0}), "min_rate must be a non-negative"),
            (serde_json::json!({"grid": "0s"}), "grid must be positive"),
            (serde_json::json!({"min_duration": "soon"}), "cannot parse duration"),
            (serde_json::json!({"tolerance_pct": "five"}), "invalid type"),
        ] {
            let err = WellTestVsMpfm::default().run(&[&a, &b], &group(params), &ctx).unwrap_err();
            assert!(matches!(err, Error::InvalidParams { .. }) && err.to_string().contains(message), "{err}");
        }
    }

    #[test]
    fn registry_runs_it_on_redundant_groups_only() {
        use crate::registry::{CheckConfig, Registry};
        use std::collections::BTreeMap;
        let frames = vec![meter("wt-7", 1, 100.0, |_| 6.0), meter("mpfm-7", 2, 100.0, |_| 0.0)];
        let ctx = CheckContext::from_frame(&frames[0]);
        let configs = vec![CheckConfig { id: ID.into(), params: serde_json::Value::Null, enabled: true }];
        let make = |kind| SeriesGroup {
            id: "g".into(),
            name: "Well 7".into(),
            kind,
            members: vec![
                GroupMember { series_id: "wt-7".into(), role: MemberRole::Member },
                GroupMember { series_id: "mpfm-7".into(), role: MemberRole::Member },
            ],
            params: serde_json::Value::Null,
        };
        let out =
            Registry::run_multi(&configs, &frames, &BTreeMap::new(), &[make(GroupKind::Redundant)], &ctx)
                .unwrap();
        assert_eq!(out.per_series["wt-7"].findings.len(), 1);
        let out = Registry::run_multi(&configs, &frames, &BTreeMap::new(), &[make(GroupKind::Related)], &ctx)
            .unwrap();
        assert!(out.per_series["wt-7"].findings.is_empty());
        assert!(Registry::default_multi_configs().iter().any(|c| c.id == ID));
    }
}
