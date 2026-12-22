//! `tby.meter_factor_drift` — a fiscal meter's proving history drifts or jumps beyond the
//! API MPMS Chapter 4 repeatability (catalogue #40, spec 082, ADR-0032).
//!
//! A `proving` group holds the proving history of one meter: the `factor` series is the
//! meter factor of each proving (one sample per proving, at the proving's time), the `min`
//! and `max` series the lowest and highest factor of that proving's five prover runs. On
//! the aligned grid of the members (spec 008) every bin where the factor has a value is one
//! proving; the factor values in proving order are judged by three rules:
//!
//! - `repeatability`: (max − min) / |factor| above `repeatability_pct` (default 0.05 %) —
//!   the prover runs of one proving did not repeat within the API MPMS Ch. 4 limit.
//! - `jump`: the change from the previous proving above `jump_pct` (default 0.05 %) of the
//!   previous factor — the meter factor stepped.
//! - `drift`: at least `drift_provings` (3) provings in a row moving in one direction, their
//!   total change above `drift_pct` (default 0.05 %) — the meter factor walks.
//!
//! Consecutive flagged provings of a rule are one finding on the factor series; the window
//! runs from the first to the last flagged proving (plus one grid step, or without a grid
//! the shortest spacing between the provings, one second for a lone proving). Provings are
//! discrete events: a change is judged against the previous proving, not across a gap of
//! missing provings. A proving missing one of its three values is not judged and breaks the
//! sequence: it is skipped, never bridged. A factor of 0 has no relative change.

use super::{duration_param, CheckContext, CheckOutput};
use crate::align::align;
use crate::cross::{
    in_group, member_name as name, num, with_group_params, CrossCheck, GroupKind, MemberRole, SeriesGroup,
};
use crate::error::{Error, Result};
use crate::finding::{Dimension, Finding, Metric, Severity, Window};
use crate::frame::SeriesFrame;
use crate::time::NS_PER_DAY;
use serde::{Deserialize, Serialize};
use std::collections::BTreeMap;

pub const ID: &str = "tby.meter_factor_drift";
/// Why the check did not run: the aligned grid would need more than `align::MAX_CELLS`.
pub const TOO_MANY_CELLS: &str = "the aligned grid would need too many cells";

#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(default)]
pub struct MeterFactorDrift {
    /// Allowed spread (max − min) / |factor| of one proving's runs, in percent.
    pub repeatability_pct: f64,
    /// Allowed change of the factor from the previous proving, in percent.
    pub jump_pct: f64,
    /// Provings in a row in one direction that make a drift.
    pub drift_provings: usize,
    /// Total change over those provings that makes a drift, in percent.
    pub drift_pct: f64,
    /// Alignment grid: `auto` (coarsest expected interval) or a duration.
    pub grid: String,
    pub severity: Severity,
}

impl Default for MeterFactorDrift {
    fn default() -> Self {
        Self {
            repeatability_pct: 0.05,
            jump_pct: 0.05,
            drift_provings: 3,
            drift_pct: 0.05,
            grid: "auto".into(),
            severity: Severity::Medium,
        }
    }
}

impl MeterFactorDrift {
    pub(crate) fn validate(&self) -> Result<()> {
        for (param, value) in [
            ("repeatability_pct", self.repeatability_pct),
            ("jump_pct", self.jump_pct),
            ("drift_pct", self.drift_pct),
        ] {
            if !(value.is_finite() && value > 0.0) {
                return Err(Error::InvalidParams {
                    check: ID.into(),
                    reason: format!("{param} must be a positive number"),
                });
            }
        }
        if self.drift_provings < 2 {
            return Err(Error::InvalidParams {
                check: ID.into(),
                reason: "drift_provings must be at least 2".into(),
            });
        }
        if self.grid != "auto" && duration_param(ID, "grid", &self.grid)? <= 0 {
            return Err(Error::InvalidParams { check: ID.into(), reason: "grid must be positive".into() });
        }
        Ok(())
    }
}

/// One proving: the meter factor and the lowest and highest factor of its runs.
struct Proving {
    /// Index of the proving's bin on the aligned grid (consecutive provings have consecutive
    /// bins; a missing proving leaves a gap that breaks the sequence).
    bin: usize,
    ts: i64,
    factor: f64,
    min: f64,
    max: f64,
}

/// A factor with its digits: 1.0002, not 1.0.
fn factor_str(x: f64) -> String {
    let s = format!("{x:.6}");
    s.trim_end_matches('0').trim_end_matches('.').to_string()
}

/// A run of flagged provings: their indices in the proving list.
struct Flagged {
    rule: &'static str,
    idx: Vec<usize>,
}

/// The maximal runs of a per-proving flag, split where the sequence breaks (a missing proving).
fn runs_of(flags: &[bool], seg: &[usize]) -> Vec<Vec<usize>> {
    let mut out = Vec::new();
    let mut i = 0;
    while i < flags.len() {
        if !flags[i] {
            i += 1;
            continue;
        }
        let s = i;
        while i + 1 < flags.len() && flags[i + 1] && seg[i + 1] == seg[i] {
            i += 1;
        }
        out.push((s..=i).collect());
        i += 1;
    }
    out
}

impl CrossCheck for MeterFactorDrift {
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
        &[GroupKind::Proving]
    }

    fn run(&self, frames: &[&SeriesFrame], group: &SeriesGroup, ctx: &CheckContext) -> Result<CheckOutput> {
        let p = with_group_params(self, ID, group)?;
        p.validate().map_err(in_group(group))?;
        let grid = if p.grid == "auto" { None } else { Some(duration_param(ID, "grid", &p.grid)?) };

        let mut out = CheckOutput::default();
        let aligned = align(frames, grid);
        let m = frames.len();
        if group.members.len() != m {
            return Ok(out);
        }
        let role = |r: MemberRole| group.members.iter().position(|x| x.role == r);
        let (Some(fi), Some(lo_i), Some(hi_i)) =
            (role(MemberRole::Factor), role(MemberRole::Min), role(MemberRole::Max))
        else {
            return Ok(out);
        };
        if fi >= m || lo_i >= m || hi_i >= m {
            return Ok(out);
        }

        let mut provings: Vec<Proving> = Vec::new();
        let grid_ns;
        if aligned.is_empty() {
            if aligned.grid_ns != 0 {
                // A grid was chosen but align gives no bins: its cap was hit, not an absent
                // grid. Say so instead of returning an empty, clean-looking result.
                if frames.iter().any(|f| !f.ts.is_empty()) {
                    out.skipped.push((ID.into(), TOO_MANY_CELLS.into()));
                }
                return Ok(out);
            }
            // No grid can be chosen (no expected interval and fewer than three timestamps):
            // join the three members on exact timestamps so a short history is still judged.
            grid_ns = 0;
            let usable = |j: usize, i: usize| {
                let f = frames[j];
                f.values[i].is_finite() && f.quality[i].is_usable()
            };
            let mut at: BTreeMap<i64, (f64, f64)> = BTreeMap::new();
            for (i, &t) in frames[lo_i].ts.iter().enumerate() {
                if usable(lo_i, i) {
                    at.entry(t).or_insert((0.0, f64::NAN)).0 = frames[lo_i].values[i];
                }
            }
            for (i, &t) in frames[hi_i].ts.iter().enumerate() {
                if usable(hi_i, i) {
                    at.entry(t).or_insert((f64::NAN, 0.0)).1 = frames[hi_i].values[i];
                }
            }
            // In time order, whatever order the factor frame stores its samples in.
            let mut order: Vec<usize> = (0..frames[fi].ts.len()).collect();
            order.sort_by_key(|&i| frames[fi].ts[i]);
            for i in order {
                let t = frames[fi].ts[i];
                if !usable(fi, i) {
                    continue;
                }
                if let Some(&(lo, hi)) = at.get(&t) {
                    if lo.is_finite() && hi.is_finite() {
                        provings.push(Proving {
                            bin: provings.len(),
                            ts: t,
                            factor: frames[fi].values[i],
                            min: lo,
                            max: hi,
                        });
                    }
                }
            }
        } else {
            grid_ns = aligned.grid_ns;
            for i in 0..aligned.len() {
                let (f, lo, hi) =
                    (aligned.columns[fi][i], aligned.columns[lo_i][i], aligned.columns[hi_i][i]);
                if f.is_finite() && lo.is_finite() && hi.is_finite() {
                    provings.push(Proving { bin: i, ts: aligned.ts[i], factor: f, min: lo, max: hi });
                }
            }
        }
        if provings.is_empty() {
            return Ok(out);
        }
        let target = frames[fi].meta.id.as_str();
        // One step of the finding window: the grid, or without a grid the shortest spacing
        // between the provings (one second for a lone proving) — the span of one proving.
        let step_ns = if grid_ns > 0 {
            grid_ns
        } else {
            provings
                .windows(2)
                .map(|w| w[1].ts.saturating_sub(w[0].ts))
                .filter(|&d| d > 0)
                .min()
                .unwrap_or(crate::time::NS_PER_SEC)
        };

        // Metrics: the day's mean meter factor, named after the group.
        let mut days: BTreeMap<i64, Vec<f64>> = BTreeMap::new();
        for pr in &provings {
            days.entry(pr.ts.div_euclid(NS_PER_DAY).saturating_mul(NS_PER_DAY)).or_default().push(pr.factor);
        }
        for (start, factors) in days {
            out.metrics.push(Metric {
                check_id: ID.into(),
                series_id: target.to_string(),
                name: format!("meter_factor:{}", group.id),
                ts: start,
                value: factors.iter().sum::<f64>() / factors.len() as f64,
            });
        }

        // Per-proving flags of repeatability and jump. A change is judged only between two
        // adjacent complete provings: a missing proving breaks the sequence and is not bridged.
        let n = provings.len();
        let mut seg = vec![0usize; n];
        for k in 1..n {
            seg[k] = seg[k - 1] + usize::from(provings[k].bin != provings[k - 1].bin + 1);
        }
        let mut repeat_flags = vec![false; n];
        let mut repeat_value = vec![0.0_f64; n];
        let mut jump_flags = vec![false; n];
        let mut jump_from = vec![0.0_f64; n];
        let mut jump_value = vec![0.0_f64; n];
        for k in 0..n {
            let pr = &provings[k];
            if pr.factor != 0.0 {
                let rep = (pr.max - pr.min) / pr.factor.abs() * 100.0;
                repeat_value[k] = rep;
                repeat_flags[k] = rep > p.repeatability_pct;
            }
            if k > 0 && seg[k] == seg[k - 1] && provings[k - 1].factor != 0.0 && pr.factor != 0.0 {
                let prev = provings[k - 1].factor;
                let change = (pr.factor - prev).abs() / prev.abs() * 100.0;
                jump_from[k] = prev;
                jump_value[k] = change;
                jump_flags[k] = change > p.jump_pct;
            }
        }
        // Drift: runs of adjacent provings moving in one direction; each run is its own finding.
        let mut drift_runs: Vec<Vec<usize>> = Vec::new();
        let mut i = 1;
        while i < n {
            let a = provings[i - 1].factor;
            let b = provings[i].factor;
            let d = b - a;
            if seg[i] != seg[i - 1] || a == 0.0 || b == 0.0 || d == 0.0 {
                i += 1;
                continue;
            }
            let up = d > 0.0;
            let s = i - 1;
            let mut e = i;
            while e + 1 < n && seg[e + 1] == seg[e] {
                let cur = provings[e].factor;
                let nxt = provings[e + 1].factor;
                let next = nxt - cur;
                if cur == 0.0 || nxt == 0.0 || next == 0.0 || (next > 0.0) != up {
                    break;
                }
                e += 1;
            }
            let count = e - s + 1;
            let from = provings[s].factor;
            let total = (provings[e].factor - from).abs() / from.abs() * 100.0;
            if count >= p.drift_provings && total > p.drift_pct {
                drift_runs.push((s..=e).collect());
            }
            i = e + 1;
        }

        let mut flagged: Vec<Flagged> = Vec::new();
        for idx in runs_of(&repeat_flags, &seg) {
            flagged.push(Flagged { rule: "repeatability", idx });
        }
        for idx in runs_of(&jump_flags, &seg) {
            flagged.push(Flagged { rule: "jump", idx });
        }
        for idx in drift_runs {
            flagged.push(Flagged { rule: "drift", idx });
        }

        for run in flagged {
            let first = run.idx[0];
            let last = *run.idx.last().unwrap_or(&first);
            let window = Window::new(provings[first].ts, provings[last].ts.saturating_add(step_ns));
            let mut evidence = group.evidence_base();
            let summary = match run.rule {
                "repeatability" => {
                    let worst = run.idx.iter().copied().max_by(|&a, &b| {
                        repeat_value[a].partial_cmp(&repeat_value[b]).unwrap_or(std::cmp::Ordering::Equal)
                    });
                    let (k, rep) = worst.map(|k| (k, repeat_value[k])).unwrap_or((first, 0.0));
                    evidence.extend(
                        serde_json::json!({
                            "rule": "repeatability",
                            "repeatability_pct": rep,
                            "limit_pct": p.repeatability_pct,
                            "factor": provings[k].factor,
                            "min_factor": provings[k].min,
                            "max_factor": provings[k].max,
                            "n_provings": run.idx.len(),
                            "duration_ns": window.duration(),
                        })
                        .as_object()
                        .cloned()
                        .unwrap_or_default(),
                    );
                    format!(
                        "Meter factor {} is not repeatable: a proving's runs spread {} % (limit {} %)",
                        name(frames[fi]),
                        num(rep),
                        num(p.repeatability_pct),
                    )
                }
                "jump" => {
                    let worst = run.idx.iter().copied().max_by(|&a, &b| {
                        jump_value[a].partial_cmp(&jump_value[b]).unwrap_or(std::cmp::Ordering::Equal)
                    });
                    let (k, change) = worst.map(|k| (k, jump_value[k])).unwrap_or((first, 0.0));
                    let from = jump_from[k];
                    let to = provings[k].factor;
                    let direction = if to >= from { "up" } else { "down" };
                    evidence.extend(
                        serde_json::json!({
                            "rule": "jump",
                            "jump_pct": change,
                            "limit_pct": p.jump_pct,
                            "from_factor": from,
                            "to_factor": to,
                            "direction": direction,
                            "n_provings": run.idx.len(),
                            "duration_ns": window.duration(),
                        })
                        .as_object()
                        .cloned()
                        .unwrap_or_default(),
                    );
                    format!(
                        "Meter factor {} jumps {} % from {} to {} (limit {} %)",
                        name(frames[fi]),
                        num(change),
                        factor_str(from),
                        factor_str(to),
                        num(p.jump_pct),
                    )
                }
                _ => {
                    let from = provings[first].factor;
                    let to = provings[last].factor;
                    let total = if from != 0.0 { (to - from).abs() / from.abs() * 100.0 } else { 0.0 };
                    let direction = if to >= from { "up" } else { "down" };
                    evidence.extend(
                        serde_json::json!({
                            "rule": "drift",
                            "drift_pct": total,
                            "limit_pct": p.drift_pct,
                            "from_factor": from,
                            "to_factor": to,
                            "direction": direction,
                            "n_provings": run.idx.len(),
                            "duration_ns": window.duration(),
                        })
                        .as_object()
                        .cloned()
                        .unwrap_or_default(),
                    );
                    format!(
                        "Meter factor {} drifts {} {} % over {} provings (limit {} %)",
                        name(frames[fi]),
                        direction,
                        num(total),
                        run.idx.len(),
                        num(p.drift_pct),
                    )
                }
            };
            out.findings.push(Finding::new(
                ID,
                target,
                Dimension::Accuracy,
                p.severity,
                window,
                ctx.window.overlap_fraction(&window),
                summary,
                serde_json::Value::Object(evidence),
            ));
        }

        Ok(out)
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::cross::GroupMember;
    use crate::frame::SeriesMeta;
    use crate::time::NS_PER_SEC;

    const T0: i64 = 1_704_067_200 * 1_000_000_000; // 2024-01-01T00:00Z
    const WEEK: i64 = 7 * 86_400 * NS_PER_SEC;

    fn factor_series(id: &str, values: &[f64]) -> SeriesFrame {
        let ts: Vec<i64> = (0..values.len() as i64).map(|i| T0 + i * WEEK).collect();
        let mut meta = SeriesMeta::new(id);
        meta.name = Some(id.to_uppercase());
        SeriesFrame::with_default_quality(meta, ts, values.to_vec()).unwrap()
    }

    /// A proving history: `factors` per proving, with the proving's run spread `spread` (as a
    /// relative share, e.g. 0.0006 for 0.06 %) around the factor.
    fn history(factors: &[f64], spread: f64) -> Vec<SeriesFrame> {
        let mins: Vec<f64> = factors.iter().map(|f| f - f * spread / 2.0).collect();
        let maxs: Vec<f64> = factors.iter().map(|f| f + f * spread / 2.0).collect();
        vec![factor_series("mf", factors), factor_series("mf-min", &mins), factor_series("mf-max", &maxs)]
    }

    fn group(params: serde_json::Value) -> SeriesGroup {
        SeriesGroup {
            id: "g-mf".into(),
            name: "Meter 7".into(),
            kind: GroupKind::Proving,
            members: vec![
                GroupMember { series_id: "mf".into(), role: MemberRole::Factor },
                GroupMember { series_id: "mf-min".into(), role: MemberRole::Min },
                GroupMember { series_id: "mf-max".into(), role: MemberRole::Max },
            ],
            params,
        }
    }

    fn run(frames: &[SeriesFrame], params: serde_json::Value) -> CheckOutput {
        let refs: Vec<&SeriesFrame> = frames.iter().collect();
        let ctx = CheckContext::from_frame(&frames[0]);
        MeterFactorDrift::default().run(&refs, &group(params), &ctx).unwrap()
    }

    #[test]
    fn a_proving_with_sixty_thousandths_percent_repeatability_is_flagged() {
        // Spread 0.06 % on every proving: above the API MPMS 0.05 % repeatability limit.
        let flagged = run(&history(&[1.0003; 4], 0.0006), serde_json::json!({}));
        let rep: Vec<_> = flagged.findings.iter().filter(|f| f.evidence["rule"] == "repeatability").collect();
        assert_eq!(rep.len(), 1, "{:?}", flagged.findings);
        assert_eq!(rep[0].series_id, "mf");
        assert_eq!(rep[0].evidence["n_provings"], 4);
        assert!((rep[0].evidence["repeatability_pct"].as_f64().unwrap() - 0.06).abs() < 0.001);
        assert!(rep[0].summary.contains("spread 0.06 % (limit 0.05 %)"), "{}", rep[0].summary);
        // Spread 0.04 % repeats within the limit, and a flat factor has no jump or drift.
        let quiet = run(&history(&[1.0003; 4], 0.0004), serde_json::json!({}));
        assert!(quiet.findings.is_empty(), "{:?}", quiet.findings);
        // A wider repeatability limit lets the 0.06 % pass.
        assert!(run(&history(&[1.0003; 4], 0.0006), serde_json::json!({"repeatability_pct": 0.1}))
            .findings
            .is_empty());
    }

    #[test]
    fn jump_between_successive_provings_is_flagged_with_direction() {
        let frames = history(&[1.0000, 1.0000, 1.0010, 1.0010], 0.0002);
        let out = run(&frames, serde_json::json!({}));
        let jumps: Vec<_> = out.findings.iter().filter(|f| f.evidence["rule"] == "jump").collect();
        assert_eq!(jumps.len(), 1, "{:?}", out.findings);
        assert_eq!(jumps[0].evidence["direction"], "up");
        assert!((jumps[0].evidence["jump_pct"].as_f64().unwrap() - 0.1).abs() < 0.001);
        assert!(jumps[0].summary.contains("jumps 0.1 % from 1 to 1.001"), "{}", jumps[0].summary);
        let down = history(&[1.0010, 1.0010, 1.0000, 1.0000], 0.0002);
        let out = run(&down, serde_json::json!({}));
        assert!(out
            .findings
            .iter()
            .any(|f| f.evidence["rule"] == "jump" && f.evidence["direction"] == "down"));
        // A 0.2 % jump limit passes a 0.1 % step.
        assert!(run(&frames, serde_json::json!({"jump_pct": 0.2})).findings.is_empty());
    }

    #[test]
    fn a_walk_of_three_provings_is_a_drift() {
        // 0.03 % per proving: no step exceeds the 0.05 % jump limit, 0.09 % in all does drift.
        let frames = history(&[1.0000, 1.0003, 1.0006, 1.0009], 0.0002);
        let out = run(&frames, serde_json::json!({}));
        let drift: Vec<_> = out.findings.iter().filter(|f| f.evidence["rule"] == "drift").collect();
        assert_eq!(drift.len(), 1, "{:?}", out.findings);
        assert_eq!(drift[0].evidence["n_provings"], 4);
        assert_eq!(drift[0].evidence["direction"], "up");
        assert!((drift[0].evidence["drift_pct"].as_f64().unwrap() - 0.09).abs() < 0.002);
        assert!(
            drift[0].summary.contains("drifts up 0.09 % over 4 provings (limit 0.05 %)"),
            "{}",
            drift[0].summary
        );
        // Two provings moving are not a drift (fewer than drift_provings).
        let pair = history(&[1.0000, 1.0008], 0.0002);
        assert!(!run(&pair, serde_json::json!({"jump_pct": 1.0}))
            .findings
            .iter()
            .any(|f| f.evidence["rule"] == "drift"));
        // A larger drift limit is silent.
        assert!(run(&frames, serde_json::json!({"drift_pct": 0.5})).findings.is_empty());
        // Up then down is two directions, not one walk.
        let turn = history(&[1.0000, 1.0003, 1.0006, 1.0003, 1.0000], 0.0002);
        let out = run(&turn, serde_json::json!({"drift_provings": 4}));
        assert!(!out.findings.iter().any(|f| f.evidence["rule"] == "drift"), "{:?}", out.findings);
    }

    #[test]
    fn a_proving_without_its_runs_is_not_judged() {
        // The min series has a gap at the third proving: that proving is not judged at all
        // and breaks the sequence, so the complete provings on either side are two runs.
        let mut frames = history(&[1.0000; 5], 0.0006);
        frames[1].values[2] = f64::NAN;
        let out = run(&frames, serde_json::json!({}));
        let rep: Vec<_> = out.findings.iter().filter(|f| f.evidence["rule"] == "repeatability").collect();
        assert_eq!(rep.len(), 2, "{:?}", out.findings);
        assert!(rep.iter().all(|f| f.evidence["n_provings"] == 2), "{:?}", out.findings);
    }

    #[test]
    fn a_missing_proving_is_not_bridged_by_a_jump() {
        // The second proving is missing its runs: the factor 1.0 (before) and 1.008 (after)
        // would be a 0.8 % jump if the gap were bridged; it is skipped instead.
        let mut frames = history(&[1.0, 1.0, 1.004, 1.008], 0.0002);
        frames[1].values[2] = f64::NAN;
        let out = run(&frames, serde_json::json!({}));
        assert!(!out.findings.iter().any(|f| f.evidence["rule"] == "jump"), "{:?}", out.findings);
    }

    #[test]
    fn a_missing_proving_splits_a_drift_run() {
        // A walk of 0.03 % per proving; the third proving is missing its runs, so the
        // complete provings are two on its left (below drift_provings) and one on its right:
        // no drift, even though 1.0003 to 1.0009 looks like 0.06 % if the gap were bridged.
        let mut frames = history(&[1.0, 1.0003, 1.0006, 1.0009], 0.0002);
        frames[1].values[2] = f64::NAN;
        let out = run(&frames, serde_json::json!({}));
        assert!(!out.findings.iter().any(|f| f.evidence["rule"] == "drift"), "{:?}", out.findings);
        // Without the gap the same history is one drift of four provings.
        let out = run(&history(&[1.0, 1.0003, 1.0006, 1.0009], 0.0002), serde_json::json!({}));
        let drift: Vec<_> = out.findings.iter().filter(|f| f.evidence["rule"] == "drift").collect();
        assert_eq!(drift.len(), 1, "{:?}", out.findings);
        assert_eq!(drift[0].evidence["n_provings"], 4);
    }

    #[test]
    fn a_change_from_or_to_zero_does_not_jump_or_drift() {
        let to_zero = history(&[1.0, 0.0], 0.0);
        let out = run(&to_zero, serde_json::json!({}));
        assert!(out.findings.is_empty(), "{:?}", out.findings);
        let from_zero = history(&[0.0, 1.0], 0.0);
        assert!(run(&from_zero, serde_json::json!({})).findings.is_empty());
        // A walk that ends at zero flags only the nonzero provings before it.
        let ends_at_zero = history(&[1.0, 1.0003, 1.0006, 0.0], 0.0002);
        let out = run(&ends_at_zero, serde_json::json!({}));
        let drift: Vec<_> = out.findings.iter().filter(|f| f.evidence["rule"] == "drift").collect();
        assert_eq!(drift.len(), 1, "{:?}", out.findings);
        assert_eq!(drift[0].evidence["n_provings"], 3);
        assert_eq!(drift[0].evidence["to_factor"], 1.0006);
    }

    #[test]
    fn opposite_drift_runs_are_separate_findings() {
        // Up over three provings, then down over three: each run keeps its own excursion
        // instead of one merged finding with zero net change.
        let frames = history(&[1.0, 1.0003, 1.0006, 1.0003, 1.0], 0.0002);
        let out = run(&frames, serde_json::json!({}));
        let drift: Vec<_> = out.findings.iter().filter(|f| f.evidence["rule"] == "drift").collect();
        assert_eq!(drift.len(), 2, "{:?}", out.findings);
        assert_eq!(drift[0].evidence["direction"], "up");
        assert_eq!(drift[1].evidence["direction"], "down");
        for f in &drift {
            assert_eq!(f.evidence["n_provings"], 3);
            assert!(f.evidence["drift_pct"].as_f64().unwrap() > 0.05, "{:?}", f.evidence);
        }
    }

    #[test]
    fn a_short_history_without_a_grid_is_still_judged() {
        // One proving has too few timestamps for a grid: repeatability is still checked.
        let frames = history(&[1.0], 0.0006);
        let out = run(&frames, serde_json::json!({}));
        let rep: Vec<_> = out.findings.iter().filter(|f| f.evidence["rule"] == "repeatability").collect();
        assert_eq!(rep.len(), 1, "{:?}", out.findings);
        assert!((rep[0].evidence["repeatability_pct"].as_f64().unwrap() - 0.06).abs() < 0.001);
        // Without a grid a lone proving still has a positive window and a score.
        assert_eq!(rep[0].window.duration(), NS_PER_SEC);
        assert!(rep[0].score_impact > 0.0, "{}", rep[0].score_impact);
        // Two provings: the factor stepping 0.1 % is a jump.
        let two = history(&[1.0, 1.001], 0.0002);
        let out = run(&two, serde_json::json!({}));
        assert!(out.findings.iter().any(|f| f.evidence["rule"] == "jump"), "{:?}", out.findings);
    }

    #[test]
    fn a_short_history_in_descending_order_judges_in_time_order() {
        // Two provings stored later-first, with no grid: the jump is from 1.0 to 1.001 (up).
        let frames = history(&[1.0, 1.001], 0.0002);
        let reversed: Vec<SeriesFrame> = frames
            .into_iter()
            .map(|f| {
                let ts: Vec<i64> = f.ts.iter().rev().copied().collect();
                let values: Vec<f64> = f.values.iter().rev().copied().collect();
                SeriesFrame::with_default_quality(f.meta.clone(), ts, values).unwrap()
            })
            .collect();
        let out = run(&reversed, serde_json::json!({}));
        let jumps: Vec<_> = out.findings.iter().filter(|f| f.evidence["rule"] == "jump").collect();
        assert_eq!(jumps.len(), 1, "{:?}", out.findings);
        assert_eq!(jumps[0].evidence["direction"], "up");
        assert_eq!(jumps[0].evidence["from_factor"], 1.0);
        assert_eq!(jumps[0].evidence["to_factor"], 1.001);
    }

    #[test]
    fn a_finding_share_is_clipped_to_the_evaluation_window() {
        // Two provings a week apart, only the second flagged for repeatability: its finding
        // window reaches one step past it, which lies outside the evaluation window.
        let mut frames = history(&[1.0, 1.0], 0.0002);
        frames[1].values[1] = 0.9997;
        frames[2].values[1] = 1.0007;
        let out = run(&frames, serde_json::json!({"grid": "7d", "repeatability_pct": 0.05}));
        let rep: Vec<_> = out.findings.iter().filter(|f| f.evidence["rule"] == "repeatability").collect();
        assert_eq!(rep.len(), 1, "{:?}", out.findings);
        // Evaluation window: T0 .. T0 + WEEK + 1 ns; the finding's grid bin (epoch-anchored)
        // ends one grid step past the evaluation window: the share is clipped to the overlap.
        assert_eq!(rep[0].window.duration(), WEEK);
        let bin_start = (T0 + WEEK).div_euclid(WEEK) * WEEK;
        assert_eq!(rep[0].window, Window::new(bin_start, bin_start + WEEK));
        assert!(rep[0].window.end > T0 + WEEK);
        let clipped = ((T0 + WEEK + 1 - bin_start) as f64 / (WEEK + 1) as f64).clamp(0.0, 1.0);
        let unclipped = WEEK as f64 / (WEEK + 1) as f64;
        assert!((clipped - unclipped).abs() > 0.1, "the test needs a real clip");
        let share = rep[0].score_impact / rep[0].severity.weight();
        assert!((share - clipped).abs() < 1e-6, "share {share}, expected {clipped}");
    }

    #[test]
    fn a_grid_over_the_cell_cap_reports_itself_skipped() {
        // Three members 200 days apart on a 1 s grid need more cells than `align` builds.
        let far = 200 * 86_400 * NS_PER_SEC;
        let frames: Vec<SeriesFrame> = ["mf", "mf-min", "mf-max"]
            .iter()
            .map(|id| {
                let mut meta = SeriesMeta::new(*id);
                meta.name = Some(id.to_string());
                SeriesFrame::with_default_quality(meta, vec![T0, T0 + far], vec![1.0, 1.0]).unwrap()
            })
            .collect();
        let out = run(&frames, serde_json::json!({"grid": "1s"}));
        assert!(out.findings.is_empty(), "{:?}", out.findings);
        assert_eq!(out.skipped, vec![(ID.to_string(), TOO_MANY_CELLS.to_string())]);
    }

    #[test]
    fn bad_params_are_invalid() {
        let frames = history(&[1.0000; 3], 0.0002);
        let refs: Vec<&SeriesFrame> = frames.iter().collect();
        let ctx = CheckContext::from_frame(&frames[0]);
        for (params, message) in [
            (serde_json::json!({"repeatability_pct": 0.0}), "repeatability_pct must be a positive"),
            (serde_json::json!({"jump_pct": -1.0}), "jump_pct must be a positive"),
            (serde_json::json!({"drift_pct": 0.0}), "drift_pct must be a positive"),
            (serde_json::json!({"drift_provings": 1}), "drift_provings must be at least 2"),
            (serde_json::json!({"grid": "0s"}), "grid must be positive"),
            (serde_json::json!({"jump_pct": "big"}), "invalid type"),
        ] {
            let err = MeterFactorDrift::default().run(&refs, &group(params), &ctx).unwrap_err();
            assert!(matches!(err, Error::InvalidParams { .. }) && err.to_string().contains(message), "{err}");
        }
    }

    #[test]
    fn registry_runs_it_on_proving_groups_only() {
        use crate::registry::{CheckConfig, Registry};
        let frames = history(&[1.0003; 4], 0.0006);
        let ctx = CheckContext::from_frame(&frames[0]);
        let configs = vec![CheckConfig { id: ID.into(), params: serde_json::Value::Null, enabled: true }];
        let out =
            Registry::run_multi(&configs, &frames, &BTreeMap::new(), &[group(serde_json::Value::Null)], &ctx)
                .unwrap();
        assert_eq!(out.per_series["mf"].findings.len(), 1);
        let related = SeriesGroup {
            id: "g-mf".into(),
            name: "Meter 7".into(),
            kind: GroupKind::Related,
            members: frames
                .iter()
                .map(|f| GroupMember { series_id: f.meta.id.clone(), role: MemberRole::Member })
                .collect(),
            params: serde_json::Value::Null,
        };
        let out = Registry::run_multi(&configs, &frames, &BTreeMap::new(), &[related], &ctx).unwrap();
        assert!(out.per_series["mf"].findings.is_empty());
        assert!(Registry::default_multi_configs().iter().any(|c| c.id == ID));
    }
}
