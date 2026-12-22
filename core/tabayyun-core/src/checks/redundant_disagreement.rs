//! `tby.redundant_disagreement` — redundant sensors disagree (catalogue #23, spec 010).
//!
//! The members of a `redundant` group measure the same quantity. After alignment (spec 008)
//! a bin counts when at least two members have a value. With two members the difference
//! d = A − B is compared with the tolerance around zero, so a constant bias larger than the
//! noise is a disagreement. With three or more, each member is compared with the bin's
//! median, and a bin where exactly one member deviates names that member as the bin's
//! suspect. Runs of disagreeing bins shorter than `min_duration` are dropped, the rest merge
//! when they are closer than `min_duration`, and each episode becomes one finding, attached to
//! the member that was the suspect in at least 80 % of its bins (else to the first member,
//! `suspect` null).
//!
//! Tolerance: `tolerance` (engineering units), else `sis_discrepancy` (the limit the SIS of
//! the loop is configured with), else `tolerance_pct` of the members' median magnitude, else
//! automatic: k × 1.4826 × MAD of the differences (pair) or of the deviations from the bin
//! median (three or more), floored at twice the coarsest member resolution.
//!
//! Growing deviation (spec 078): a member whose absolute deviation stays within the tolerance
//! but grows steadily over the trailing `growth_window` (Theil–Sen slope, Kendall's τ at least
//! 0.6, fitted growth ≥ `growth_min`, a quarter of the tolerance by default) gives a finding of
//! its own before it crosses the limit, so the transmitter is calibrated before the SIS trips.

use super::level_drift::theil_sen;
use super::{duration_param, CheckContext, CheckOutput};
use crate::align::align;
use crate::cross::{
    episodes, member_name as name, num, with_group_params, CrossCheck, GroupKind, SeriesGroup,
};
use crate::error::{Error, Result};
use crate::finding::{Dimension, Finding, Metric, Severity, Window};
use crate::frame::SeriesFrame;
use crate::profile::{median_mad, resolution};
use crate::time::{format_duration, NS_PER_DAY};
use serde::{Deserialize, Serialize};

pub const ID: &str = "tby.redundant_disagreement";
/// Share of an episode's bins in which one member must be the suspect to be named.
const SUSPECT_SHARE: f64 = 0.8;
/// Least Kendall's τ (with the sign of the slope) of a growing deviation: a steady growth, not
/// a daily swing (a sinusoid over one day has |τ| around 0.5).
const GROWTH_MIN_TAU: f64 = 0.6;
/// Bins a growing-deviation fit needs, and the most it uses (evenly thinned beyond that).
const GROWTH_MIN_BINS: usize = 6;
const GROWTH_MAX_BINS: usize = 200;

#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(default)]
pub struct RedundantDisagreement {
    /// Allowed absolute difference, in the members' engineering unit.
    pub tolerance: Option<f64>,
    /// The discrepancy limit the SIS of the loop is configured with (engineering units);
    /// overrides the learned tolerance when no explicit `tolerance` is set.
    pub sis_discrepancy: Option<f64>,
    /// Allowed difference as a percentage of the members' median magnitude.
    pub tolerance_pct: Option<f64>,
    /// Automatic tolerance = k × 1.4826 × MAD of the differences.
    pub k: f64,
    /// A disagreement must last this long; shorter gaps between disagreements merge.
    pub min_duration: String,
    /// Alignment grid: `auto` (coarsest expected interval) or a duration.
    pub grid: String,
    /// A growing deviation is judged over this trailing window.
    pub growth_window: String,
    /// Fitted growth of the absolute deviation at which a growing deviation is flagged; default
    /// a quarter of the effective tolerance.
    pub growth_min: Option<f64>,
    pub growth_severity: Severity,
    pub severity: Severity,
}

impl Default for RedundantDisagreement {
    fn default() -> Self {
        Self {
            tolerance: None,
            sis_discrepancy: None,
            tolerance_pct: None,
            k: 4.0,
            min_duration: "15m".into(),
            grid: "auto".into(),
            growth_window: "24h".into(),
            growth_min: None,
            growth_severity: Severity::Medium,
            severity: Severity::High,
        }
    }
}

/// Per bin: each member's signed deviation (NaN when absent), how many members are present,
/// and the bin's suspect.
struct Bin {
    ts: i64,
    deviations: Vec<f64>,
    present: usize,
    disagrees: bool,
    suspect: Option<usize>,
}

fn median(xs: &[f64]) -> Option<f64> {
    median_mad(xs).map(|(m, _)| m)
}

impl RedundantDisagreement {
    /// The tolerance to judge with and where it came from (`param`, `sis`, `pct` or `auto`).
    fn tolerance(&self, frames: &[&SeriesFrame], deviations: &[f64]) -> Result<(f64, &'static str)> {
        let invalid = |reason: &str| Error::InvalidParams { check: ID.into(), reason: reason.into() };
        if let Some(d) = self.sis_discrepancy {
            if !(d.is_finite() && d > 0.0) {
                return Err(invalid("sis_discrepancy must be a positive number"));
            }
        }
        if let Some(t) = self.tolerance {
            if !(t.is_finite() && t > 0.0) {
                return Err(invalid("tolerance must be a positive number"));
            }
            return Ok((t, "param"));
        }
        if let Some(d) = self.sis_discrepancy {
            return Ok((d, "sis"));
        }
        if let Some(pct) = self.tolerance_pct {
            if !(pct.is_finite() && pct > 0.0) {
                return Err(invalid("tolerance_pct must be a positive number"));
            }
            let magnitudes: Vec<f64> = frames
                .iter()
                .flat_map(|f| f.values.iter().filter(|v| v.is_finite()).map(|v| v.abs()))
                .collect();
            let scale = median(&magnitudes).unwrap_or(0.0);
            // Members that mostly read 0 (an idle line) have scale 0: floor like the auto case.
            return Ok(((pct / 100.0 * scale).max(resolution_floor(frames)).max(f64::MIN_POSITIVE), "pct"));
        }
        if !(self.k.is_finite() && self.k > 0.0) {
            return Err(invalid("k must be a positive number"));
        }
        let spread = median_mad(deviations).map_or(0.0, |(_, mad)| self.k * 1.4826 * mad);
        Ok((spread.max(resolution_floor(frames)).max(f64::MIN_POSITIVE), "auto"))
    }
}

/// Twice the coarsest member resolution (metadata, else estimated from the data): identical
/// quantised readings would otherwise give a zero tolerance, judged finer than the
/// instruments read.
fn resolution_floor(frames: &[&SeriesFrame]) -> f64 {
    frames.iter().filter_map(|f| f.meta.resolution.or_else(|| resolution(&f.values))).fold(0.0_f64, f64::max)
        * 2.0
}

impl CrossCheck for RedundantDisagreement {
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
        let invalid = |reason: &str| Error::InvalidParams {
            check: ID.into(),
            reason: format!("group {}: {reason}", group.id),
        };
        // Param errors from the helpers name the group too, whatever closure built them.
        let in_group = |e: Error| match e {
            Error::InvalidParams { check, reason } if !reason.starts_with("group ") => {
                Error::InvalidParams { check, reason: format!("group {}: {reason}", group.id) }
            }
            e => e,
        };
        let min_duration = duration_param(ID, "min_duration", &p.min_duration).map_err(in_group)?;
        let grid = if p.grid == "auto" {
            None
        } else {
            Some(duration_param(ID, "grid", &p.grid).map_err(in_group)?)
        };
        if grid.is_some_and(|g| g <= 0) {
            return Err(invalid("grid must be positive"));
        }
        let growth_window = duration_param(ID, "growth_window", &p.growth_window).map_err(in_group)?;
        if growth_window <= 0 {
            return Err(invalid("growth_window must be positive"));
        }
        if let Some(g) = p.growth_min {
            if !(g.is_finite() && g > 0.0) {
                return Err(invalid("growth_min must be a positive number"));
            }
        }
        let mut out = CheckOutput::default();
        let aligned = align(frames, grid);
        let m = frames.len();
        if aligned.is_empty() || m < 2 {
            return Ok(out);
        }

        // Deviations: for a pair, both members carry d = A − B (the pair's difference); for
        // three or more, each member's distance from the bin median.
        let mut bins: Vec<Bin> = Vec::with_capacity(aligned.len());
        for i in 0..aligned.len() {
            let values: Vec<f64> = aligned.columns.iter().map(|c| c[i]).collect();
            let present: Vec<f64> = values.iter().copied().filter(|v| v.is_finite()).collect();
            if present.len() < 2 {
                continue; // a single member cannot disagree with anyone
            }
            let deviations: Vec<f64> = if m == 2 {
                let d = values[0] - values[1];
                vec![d, d]
            } else {
                let med = median(&present).unwrap_or(f64::NAN);
                values.iter().map(|v| v - med).collect()
            };
            bins.push(Bin {
                ts: aligned.ts[i],
                deviations,
                present: present.len(),
                disagrees: false,
                suspect: None,
            });
        }
        let pooled = pooled_deviations(&bins, m);
        let (tol, source) = p.tolerance(frames, &pooled).map_err(in_group)?;
        // A pair's auto tolerance is centred at zero, not at the typical difference, so a
        // constant bias larger than the noise is a disagreement.
        for b in &mut bins {
            let deviating: Vec<usize> = (0..m).filter(|&j| b.deviations[j].abs() > tol).collect();
            b.disagrees = !deviating.is_empty();
            let present = b.deviations.iter().filter(|d| d.is_finite()).count();
            if m >= 3 && present >= 3 && deviating.len() == 1 {
                b.suspect = Some(deviating[0]);
            }
        }

        let group_key = &group.id;
        self.metrics(frames, &bins, group_key, &mut out);

        let ts: Vec<i64> = bins.iter().map(|b| b.ts).collect();
        let flags: Vec<bool> = bins.iter().map(|b| b.disagrees).collect();

        let unit = frames[0].meta.unit.as_deref().map(|u| format!(" {u}")).unwrap_or_default();
        for ep in episodes(&ts, &flags, aligned.grid_ns, min_duration) {
            let (w, idx) = (ep.window, ep.bins);
            let mut counts = vec![0usize; m];
            for &k in &idx {
                if let Some(j) = bins[k].suspect {
                    counts[j] += 1;
                }
            }
            let suspect = (0..m).find(|&j| counts[j] as f64 >= SUSPECT_SHARE * idx.len() as f64);
            // The size of the disagreement: the suspect's distance, else the largest member's.
            let sizes: Vec<f64> = idx
                .iter()
                .map(|&k| match suspect {
                    Some(j) => bins[k].deviations[j].abs(),
                    None => bins[k]
                        .deviations
                        .iter()
                        .filter(|d| d.is_finite())
                        .fold(0.0_f64, |a, d| a.max(d.abs())),
                })
                .filter(|d| d.is_finite())
                .collect();
            let max_abs = sizes.iter().fold(0.0_f64, |a, &d| a.max(d));
            let mean_abs = sizes.iter().sum::<f64>() / sizes.len().max(1) as f64;
            let target = frames[suspect.unwrap_or(0)];
            let dur = format_duration(w.duration());
            let summary = match suspect {
                Some(j) => {
                    let others: Vec<&str> = (0..m).filter(|&o| o != j).map(|o| name(frames[o])).collect();
                    format!(
                        "{} reads up to {}{unit} away from {} for {dur} (tolerance {}{unit})",
                        name(frames[j]),
                        num(max_abs),
                        others.join("/"),
                        num(tol)
                    )
                }
                None if m == 2 => format!(
                    "{} and {} disagree by up to {}{unit} for {dur} (tolerance {}{unit}); cannot tell which is off",
                    name(frames[0]),
                    name(frames[1]),
                    num(max_abs),
                    num(tol)
                ),
                None => format!(
                    "{} disagree by up to {}{unit} for {dur} (tolerance {}{unit}); no single member stands out",
                    frames.iter().map(|f| name(f)).collect::<Vec<_>>().join("/"),
                    num(max_abs),
                    num(tol)
                ),
            };
            let mut evidence = group.evidence_base();
            evidence.extend(
                serde_json::json!({
                    "suspect": suspect.map(|j| frames[j].meta.id.clone()),
                    "tolerance": tol, "tolerance_source": source,
                    "max_abs_diff": max_abs, "mean_abs_diff": mean_abs,
                    "duration_ns": w.duration(), "n_points": idx.len(),
                })
                .as_object()
                .cloned()
                .unwrap_or_default(),
            );
            let fraction = w.duration() as f64 / ctx.window.duration().max(1) as f64;
            out.findings.push(Finding::new(
                ID,
                &target.meta.id,
                Dimension::Accuracy,
                p.severity,
                w,
                fraction,
                summary,
                serde_json::Value::Object(evidence),
            ));
        }

        // Growing deviations (spec 078): a member within the tolerance whose deviation grows
        // steadily toward it. A pair's difference is fitted once and names no suspect.
        let growth_min = p.growth_min.unwrap_or(0.25 * tol);
        let growth_source = if p.growth_min.is_some() { "param" } else { "fraction" };
        for j in 0..if m == 2 { 1 } else { m } {
            for g in growing_stretches(&bins, j, m, growth_window, growth_min, aligned.grid_ns) {
                let suspect = if m >= 3 { Some(frames[j].meta.id.clone()) } else { None };
                let target = if m == 2 { frames[0] } else { frames[j] };
                let dur = format_duration(g.window.duration());
                let summary = match suspect {
                    Some(_) => {
                        let others: Vec<&str> =
                            (0..m).filter(|&o| o != j).map(|o| name(frames[o])).collect();
                        format!(
                            "{} drifts from {}: deviation grows by {}{unit} over {dur} to {}{unit} (tolerance {}{unit})",
                            name(frames[j]),
                            others.join("/"),
                            num(g.growth),
                            num(g.deviation),
                            num(tol)
                        )
                    }
                    None => format!(
                        "{} and {} drift apart: difference grows by {}{unit} over {dur} to {}{unit} (tolerance {}{unit}); cannot tell which is off",
                        name(frames[0]),
                        name(frames[1]),
                        num(g.growth),
                        num(g.deviation),
                        num(tol)
                    ),
                };
                let mut evidence = group.evidence_base();
                evidence.extend(
                    serde_json::json!({
                        "rule": "growing_deviation",
                        "suspect": suspect,
                        "tolerance": tol, "tolerance_source": source,
                        "growth_min": growth_min, "growth_source": growth_source,
                        "growth_window_ns": growth_window,
                        "growth": g.growth, "slope_per_day": g.slope, "tau": g.tau,
                        "deviation": g.deviation,
                        "max_abs_diff": g.max_abs, "mean_abs_diff": g.mean_abs,
                        "duration_ns": g.window.duration(), "n_points": g.n_points,
                    })
                    .as_object()
                    .cloned()
                    .unwrap_or_default(),
                );
                out.findings.push(Finding::new(
                    ID,
                    &target.meta.id,
                    Dimension::Accuracy,
                    p.growth_severity,
                    g.window,
                    g.window.duration() as f64 / ctx.window.duration().max(1) as f64,
                    summary,
                    serde_json::Value::Object(evidence),
                ));
            }
        }
        Ok(out)
    }
}

impl RedundantDisagreement {
    /// Per member and UTC day, the largest |deviation|, named after the group so a series in
    /// two redundant groups keeps both lines.
    fn metrics(&self, frames: &[&SeriesFrame], bins: &[Bin], group_key: &str, out: &mut CheckOutput) {
        let name = format!("max_abs_diff:{group_key}");
        for (j, f) in frames.iter().enumerate() {
            let mut day: Option<(i64, f64)> = None;
            let flush = |d: Option<(i64, f64)>, out: &mut CheckOutput| {
                if let Some((start, v)) = d {
                    out.metrics.push(Metric {
                        check_id: ID.into(),
                        series_id: f.meta.id.clone(),
                        name: name.clone(),
                        ts: start,
                        value: v,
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
                    Some((s, v)) if s == start => day = Some((s, v.max(d.abs()))),
                    _ => {
                        flush(day, out);
                        day = Some((start, d.abs()));
                    }
                }
            }
            flush(day, out);
        }
    }
}

/// The deviations the automatic tolerance is estimated from. For a pair, the difference once
/// per bin. For three or more, every member's distance from the bin median, except that in a
/// bin with an odd number of values one member *is* the median: its 0 is not a measurement of
/// agreement, and pooling it would shrink the MAD (by about half for three members) and flag
/// ordinary noise as disagreement.
fn pooled_deviations(bins: &[Bin], m: usize) -> Vec<f64> {
    if m == 2 {
        return bins.iter().map(|b| b.deviations[0]).collect();
    }
    let mut pooled = Vec::with_capacity(bins.len() * m);
    for b in bins {
        let present: Vec<f64> = b.deviations.iter().copied().filter(|d| d.is_finite()).collect();
        let median_member =
            if present.len() % 2 == 1 { present.iter().position(|d| *d == 0.0) } else { None };
        pooled.extend(present.iter().enumerate().filter(|(k, _)| Some(*k) != median_member).map(|(_, d)| *d));
    }
    pooled
}

/// The signed deviation of member `j`: its distance from the bin median for three or more
/// members, the pair's difference for a pair (fitted once, for `j == 0`).
fn signed_deviation(b: &Bin, j: usize, m: usize) -> f64 {
    if m == 2 {
        b.deviations[0]
    } else {
        b.deviations[j]
    }
}

/// One growing stretch of a member: the fit and the numbers a finding reports.
struct GrowthFit {
    window: Window,
    slope: f64,
    tau: f64,
    growth: f64,
    deviation: f64,
    max_abs: f64,
    mean_abs: f64,
    n_points: usize,
}

/// Kendall's τ between the two axes (pairs with a tie in x are skipped).
fn kendall_tau(x: &[f64], y: &[f64]) -> f64 {
    let n = x.len().min(y.len());
    let (mut concordant, mut discordant) = (0i64, 0i64);
    for i in 0..n {
        for j in (i + 1)..n {
            let dx = x[j] - x[i];
            if dx == 0.0 {
                continue;
            }
            let p = dx * (y[j] - y[i]);
            if p > 0.0 {
                concordant += 1;
            } else if p < 0.0 {
                discordant += 1;
            }
        }
    }
    let total = concordant + discordant;
    if total == 0 {
        0.0
    } else {
        (concordant - discordant) as f64 / total as f64
    }
}

/// Evenly thinned bins (first and last kept) so the O(n²) fit stays bounded on fine data.
fn thin<'a>(bins: &[&'a Bin], max: usize) -> Vec<&'a Bin> {
    if bins.len() <= max || max < 2 {
        return bins.to_vec();
    }
    (0..max).map(|i| bins[i * (bins.len() - 1) / (max - 1)]).collect()
}

/// The growing stretches of member `j` (spec 078): runs of quiet bins (the member present
/// within the tolerance) whose trailing `growth_window` (at least half a window, 6 bins) shows
/// a steady growth of the absolute deviation by at least `growth_min` away from zero. With
/// three or more members a bin in which fewer than three members are present is left out of
/// the fit: the deviation is measured from the bin median, and with only two values that
/// median is the upper of the two, so the lower, healthy member would carry the whole
/// difference and be named as the suspect while the drifting member shows 0 (spec 078 review).
fn growing_stretches(
    bins: &[Bin],
    j: usize,
    m: usize,
    growth_window: i64,
    growth_min: f64,
    grid_ns: i64,
) -> Vec<GrowthFit> {
    let usable = |b: &Bin| b.deviations[j].is_finite() && !b.disagrees && (m == 2 || b.present >= m.min(3));
    let mut out = Vec::new();
    let mut i = 0;
    while i < bins.len() {
        if !usable(&bins[i]) {
            i += 1;
            continue;
        }
        let start = i;
        while i < bins.len() && usable(&bins[i]) {
            i += 1;
        }
        let stretch = &bins[start..i];
        let end_ts = stretch[stretch.len() - 1].ts;
        let from_ts = end_ts.saturating_sub(growth_window);
        let fitted: Vec<&Bin> = stretch.iter().filter(|b| b.ts >= from_ts).collect();
        if fitted.len() < GROWTH_MIN_BINS {
            continue;
        }
        let first_ts = fitted[0].ts;
        if (end_ts - first_ts).saturating_mul(2) < growth_window {
            continue;
        }
        let pts = thin(&fitted, GROWTH_MAX_BINS);
        let xs: Vec<f64> = pts.iter().map(|b| (b.ts - first_ts) as f64 / NS_PER_DAY as f64).collect();
        let ys: Vec<f64> = pts.iter().map(|b| signed_deviation(b, j, m)).collect();
        let Some(slope) = theil_sen(&xs, &ys) else { continue };
        if !slope.is_finite() || slope == 0.0 {
            continue;
        }
        // Theil–Sen intercept: the line through the medians of both axes.
        let (Some(mx), Some(my)) = (median(&xs), median(&ys)) else { continue };
        let intercept = my - slope * mx;
        let x_end = (end_ts - first_ts) as f64 / NS_PER_DAY as f64;
        let growth = (intercept + slope * x_end).abs() - intercept.abs();
        if !(growth.is_finite() && growth > 0.0 && growth >= growth_min) {
            continue;
        }
        let tau = kendall_tau(&xs, &ys);
        if tau * slope <= 0.0 || tau.abs() < GROWTH_MIN_TAU {
            continue;
        }
        let abs: Vec<f64> = fitted.iter().map(|b| signed_deviation(b, j, m).abs()).collect();
        out.push(GrowthFit {
            window: Window::new(first_ts, end_ts.saturating_add(grid_ns)),
            slope,
            tau,
            growth,
            deviation: abs[abs.len() - 1],
            max_abs: abs.iter().fold(0.0_f64, |a, &d| a.max(d)),
            mean_abs: abs.iter().sum::<f64>() / abs.len() as f64,
            n_points: fitted.len(),
        });
    }
    out
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::cross::{GroupMember, MemberRole};
    use crate::frame::SeriesMeta;
    use crate::synth::Rng;
    use crate::time::NS_PER_MIN;

    const T0: i64 = 1_704_067_200 * 1_000_000_000; // 2024-01-01T00:00Z
    const N: usize = 2 * 1440; // two days of minutes

    /// A shared process value plus independent sensor noise; `shift(i)` offsets the sensor.
    fn sensor(id: &str, seed: u64, scale: f64, shift: impl Fn(usize) -> f64) -> SeriesFrame {
        let mut rng = Rng::new(seed);
        let values = (0..N)
            .map(|i| {
                scale * (50.0 + 5.0 * (i as f64 / 1440.0 * std::f64::consts::TAU).sin())
                    + shift(i)
                    + 0.05 * rng.normal()
            })
            .collect();
        let ts = (0..N as i64).map(|i| T0 + i * NS_PER_MIN).collect();
        let mut meta = SeriesMeta::new(id);
        meta.name = Some(id.to_uppercase());
        meta.unit = Some("bar".into());
        SeriesFrame::with_default_quality(meta, ts, values).unwrap()
    }

    fn run(frames: &[&SeriesFrame], params: serde_json::Value) -> CheckOutput {
        let group = SeriesGroup {
            id: "g-pt".into(),
            name: "PT-101".into(),
            kind: GroupKind::Redundant,
            members: frames
                .iter()
                .map(|f| GroupMember { series_id: f.meta.id.clone(), role: MemberRole::Member })
                .collect(),
            params,
        };
        let ctx = CheckContext::from_frame(frames[0]);
        RedundantDisagreement::default().run(frames, &group, &ctx).unwrap()
    }

    /// Minutes `[from, to)` of the first day.
    fn during(from: usize, to: usize, by: f64) -> impl Fn(usize) -> f64 {
        move |i| if (from..to).contains(&i) { by } else { 0.0 }
    }

    #[test]
    fn two_of_three_names_suspect() {
        let a = sensor("pt-101a", 1, 1.0, |_| 0.0);
        let b = sensor("pt-101b", 2, 1.0, during(600, 960, 3.0)); // +3 bar for 6 h
        let c = sensor("pt-101c", 3, 1.0, |_| 0.0);
        let out = run(&[&a, &b, &c], serde_json::json!({"tolerance": 1.0}));
        assert_eq!(out.findings.len(), 1, "{:?}", out.findings);
        let f = &out.findings[0];
        assert_eq!(f.series_id, "pt-101b");
        assert_eq!(f.evidence["suspect"], "pt-101b");
        assert_eq!(f.evidence["tolerance_source"], "param");
        assert_eq!((f.window.start, f.window.end), (T0 + 600 * NS_PER_MIN, T0 + 960 * NS_PER_MIN));
        assert!((f.evidence["max_abs_diff"].as_f64().unwrap() - 3.0).abs() < 0.3);
        assert_eq!(
            f.summary,
            format!(
                "PT-101B reads up to {} bar away from PT-101A/PT-101C for 6h (tolerance 1 bar)",
                num(f.evidence["max_abs_diff"].as_f64().unwrap())
            )
        );
        // One metric point per member and day, named after the group.
        assert_eq!(out.metrics.iter().filter(|m| m.name == "max_abs_diff:g-pt").count(), 3 * 2);
    }

    #[test]
    fn pair_without_suspect() {
        let a = sensor("ft-1", 1, 1.0, |_| 0.0);
        let b = sensor("ft-2", 2, 1.0, during(300, 330, 2.0));
        let out = run(&[&a, &b], serde_json::json!({"tolerance": 1.0}));
        assert_eq!(out.findings.len(), 1, "{:?}", out.findings);
        let f = &out.findings[0];
        assert_eq!(f.series_id, "ft-1");
        assert!(f.evidence["suspect"].is_null());
        assert_eq!(f.evidence["duration_ns"], 30 * NS_PER_MIN);
        assert!(f.summary.ends_with("cannot tell which is off"), "{}", f.summary);
    }

    #[test]
    fn short_blip_ignored() {
        let a = sensor("ft-1", 1, 1.0, |_| 0.0);
        let b = sensor("ft-2", 2, 1.0, during(300, 310, 2.0));
        assert!(run(&[&a, &b], serde_json::json!({"tolerance": 1.0})).findings.is_empty());
        // Two 10-minute blips 5 minutes apart stay below the minimum: short runs go first.
        let c = sensor("ft-2", 2, 1.0, |i| {
            if (300..310).contains(&i) || (315..325).contains(&i) {
                2.0
            } else {
                0.0
            }
        });
        assert!(run(&[&a, &c], serde_json::json!({"tolerance": 1.0})).findings.is_empty());
        // Two 20-minute disagreements 10 minutes apart merge into one episode.
        let d = sensor("ft-2", 2, 1.0, |i| {
            if (300..320).contains(&i) || (330..350).contains(&i) {
                2.0
            } else {
                0.0
            }
        });
        let out = run(&[&a, &d], serde_json::json!({"tolerance": 1.0}));
        assert_eq!(out.findings.len(), 1);
        assert_eq!(out.findings[0].window.duration(), 50 * NS_PER_MIN);
    }

    #[test]
    fn auto_tolerance_catches_bias() {
        let a = sensor("tt-1", 1, 1.0, |_| 0.0);
        let b = sensor("tt-2", 2, 1.0, |_| 0.5); // a constant half-bar bias, noise 0.05
        let out = run(&[&a, &b], serde_json::Value::Null);
        assert_eq!(out.findings.len(), 1, "{:?}", out.findings);
        let f = &out.findings[0];
        assert_eq!(f.evidence["tolerance_source"], "auto");
        assert!(f.evidence["tolerance"].as_f64().unwrap() < 0.5);
        assert_eq!(f.window.duration(), N as i64 * NS_PER_MIN);
        // Without a bias the same noise stays silent.
        let c = sensor("tt-2", 2, 1.0, |_| 0.0);
        assert!(run(&[&a, &c], serde_json::Value::Null).findings.is_empty());
    }

    #[test]
    fn auto_tolerance_three_members_ignores_the_median_members_zero() {
        // Three healthy meters (noise 0.05 bar each) and single-minute episodes allowed: with
        // the median member's 0 in the pool the tolerance halves and ~18 % of minutes disagree.
        let a = sensor("ft-a", 1, 1.0, |_| 0.0);
        let b = sensor("ft-b", 2, 1.0, |_| 0.0);
        let c = sensor("ft-c", 3, 1.0, |_| 0.0);
        let quiet = run(&[&a, &b, &c], serde_json::json!({"min_duration": "1m"}));
        assert!(quiet.findings.len() <= 10, "{} findings on healthy meters", quiet.findings.len());
        // A real offset on one meter is still found and blamed on it.
        let d = sensor("ft-c", 3, 1.0, during(600, 960, 0.5));
        let out = run(&[&a, &b, &d], serde_json::Value::Null);
        assert_eq!(out.findings.len(), 1, "{:?}", out.findings);
        assert_eq!(out.findings[0].evidence["suspect"], "ft-c");
        assert_eq!(out.findings[0].evidence["tolerance_source"], "auto");
    }

    #[test]
    fn pooled_deviations_drop_one_median_zero_per_odd_bin() {
        let bin = |d: &[f64]| Bin {
            ts: 0,
            deviations: d.to_vec(),
            present: d.iter().filter(|v| v.is_finite()).count(),
            disagrees: false,
            suspect: None,
        };
        let bins = [
            bin(&[-1.0, 0.0, 2.0]),           // odd: the median member's 0 goes
            bin(&[0.0, 0.0, 0.0]),            // exact agreement keeps two real zeros
            bin(&[-1.5, 0.5, f64::NAN, 1.5]), // three present, none exactly 0
            bin(&[-0.5, 0.5, 1.0, -1.0]),     // even count: no member is the median
        ];
        assert_eq!(
            pooled_deviations(&bins, 3),
            vec![-1.0, 2.0, 0.0, 0.0, -1.5, 0.5, 1.5, -0.5, 0.5, 1.0, -1.0]
        );
    }

    #[test]
    fn explicit_tolerance() {
        // Two sensors designed to differ by 5 (different tap points): auto flags it, a group
        // tolerance of 6 accepts it.
        let a = sensor("pt-in", 1, 1.0, |_| 0.0);
        let b = sensor("pt-out", 2, 1.0, |_| -5.0);
        assert_eq!(run(&[&a, &b], serde_json::Value::Null).findings.len(), 1);
        assert!(run(&[&a, &b], serde_json::json!({"tolerance": 6.0})).findings.is_empty());
    }

    #[test]
    fn pct_tolerance() {
        // Around 1000 units; a 20-unit (2 %) offset for an hour.
        let a = sensor("m-1", 1, 20.0, |_| 0.0);
        let b = sensor("m-2", 2, 20.0, during(120, 180, 20.0));
        let out = run(&[&a, &b], serde_json::json!({"tolerance_pct": 1.0}));
        assert_eq!(out.findings.len(), 1);
        assert_eq!(out.findings[0].evidence["tolerance_source"], "pct");
        assert!((out.findings[0].evidence["tolerance"].as_f64().unwrap() - 10.0).abs() < 1.0);
        assert!(run(&[&a, &b], serde_json::json!({"tolerance_pct": 5.0})).findings.is_empty());
        // `tolerance` wins over `tolerance_pct`.
        let out = run(&[&a, &b], serde_json::json!({"tolerance": 50.0, "tolerance_pct": 1.0}));
        assert!(out.findings.is_empty());
    }

    #[test]
    fn sparse_bins_ignored() {
        // b and c are missing for two hours while a reads far off: one member alone cannot
        // disagree with anyone.
        let a = sensor("pt-a", 1, 1.0, during(600, 720, 30.0));
        let mut b = sensor("pt-b", 2, 1.0, |_| 0.0);
        let mut c = sensor("pt-c", 3, 1.0, |_| 0.0);
        for i in 600..720 {
            b.values[i] = f64::NAN;
            c.values[i] = f64::NAN;
        }
        assert!(run(&[&a, &b, &c], serde_json::json!({"tolerance": 1.0})).findings.is_empty());
        // With only two of three present the bin still counts, but names no suspect.
        let mut c2 = sensor("pt-c", 3, 1.0, |_| 0.0);
        c2.values[600..720].fill(f64::NAN);
        let out = run(&[&a, &sensor("pt-b", 2, 1.0, |_| 0.0), &c2], serde_json::json!({"tolerance": 1.0}));
        assert_eq!(out.findings.len(), 1);
        assert!(out.findings[0].evidence["suspect"].is_null());
    }

    #[test]
    fn bad_params_are_invalid() {
        let a = sensor("x", 1, 1.0, |_| 0.0);
        let b = sensor("y", 2, 1.0, |_| 0.0);
        let group = |params| SeriesGroup {
            id: "g".into(),
            name: "G".into(),
            kind: GroupKind::Redundant,
            members: ["x", "y"]
                .iter()
                .map(|s| GroupMember { series_id: s.to_string(), role: MemberRole::Member })
                .collect(),
            params,
        };
        let ctx = CheckContext::from_frame(&a);
        for (params, message) in [
            (serde_json::json!({"tolerance": -1.0}), "tolerance must be a positive"),
            (serde_json::json!({"tolerance_pct": 0.0}), "tolerance_pct must be a positive"),
            (serde_json::json!({"grid": "0s"}), "grid must be positive"),
            (serde_json::json!({"min_duration": "soon"}), "cannot parse duration"),
            (serde_json::json!({"k": "big"}), "invalid type"),
        ] {
            let err = RedundantDisagreement::default().run(&[&a, &b], &group(params), &ctx).unwrap_err();
            assert!(matches!(err, Error::InvalidParams { .. }) && err.to_string().contains(message), "{err}");
        }
    }

    #[test]
    fn registry_runs_it_on_redundant_groups_only() {
        use crate::registry::{CheckConfig, Registry};
        use std::collections::BTreeMap;
        let frames = vec![sensor("ft-1", 1, 1.0, |_| 0.0), sensor("ft-2", 2, 1.0, during(300, 360, 2.0))];
        let ctx = CheckContext::from_frame(&frames[0]);
        let configs =
            vec![CheckConfig { id: ID.into(), params: serde_json::json!({"tolerance": 1.0}), enabled: true }];
        let make = |kind| SeriesGroup {
            id: "g".into(),
            name: "G".into(),
            kind,
            members: ["ft-1", "ft-2"]
                .iter()
                .map(|s| GroupMember { series_id: s.to_string(), role: MemberRole::Member })
                .collect(),
            params: serde_json::Value::Null,
        };
        let out =
            Registry::run_multi(&configs, &frames, &BTreeMap::new(), &[make(GroupKind::Redundant)], &ctx)
                .unwrap();
        assert_eq!(out.per_series["ft-1"].findings.len(), 1);
        let out = Registry::run_multi(&configs, &frames, &BTreeMap::new(), &[make(GroupKind::Related)], &ctx)
            .unwrap();
        assert!(out.per_series["ft-1"].findings.is_empty());
        assert!(Registry::default_multi_configs().iter().any(|c| c.id == ID));
    }

    #[test]
    fn pct_tolerance_on_idle_members_is_floored() {
        // Two flow meters on an idle line read 0 most of the time, with tiny quantised noise:
        // the median magnitude is 0, so the percentage alone would tolerate nothing.
        let meter = |id: &str, seed: u64| {
            let mut rng = Rng::new(seed);
            let values = (0..N)
                .map(|i| if i < N / 4 { 10.0 } else { 0.0 } + (rng.normal() * 2.0).round() * 0.01)
                .collect();
            let ts = (0..N as i64).map(|i| T0 + i * NS_PER_MIN).collect();
            SeriesFrame::with_default_quality(SeriesMeta::new(id), ts, values).unwrap()
        };
        let (a, b) = (meter("fq-1", 1), meter("fq-2", 2));
        let out = run(&[&a, &b], serde_json::json!({"tolerance_pct": 1.0}));
        assert!(out.findings.is_empty(), "{:?}", out.findings);
    }

    /// `days` days of minute samples from the same shared pattern as `sensor`.
    fn sensor_days(id: &str, seed: u64, days: usize, shift: impl Fn(usize) -> f64) -> SeriesFrame {
        let n = days * 1440;
        let mut rng = Rng::new(seed);
        let values = (0..n)
            .map(|i| {
                50.0 + 5.0 * (i as f64 / 1440.0 * std::f64::consts::TAU).sin()
                    + shift(i)
                    + 0.05 * rng.normal()
            })
            .collect();
        let ts = (0..n as i64).map(|i| T0 + i * NS_PER_MIN).collect();
        let mut meta = SeriesMeta::new(id);
        meta.name = Some(id.to_uppercase());
        meta.unit = Some("bar".into());
        SeriesFrame::with_default_quality(meta, ts, values).unwrap()
    }

    fn growth(out: &CheckOutput) -> Vec<&Finding> {
        out.findings.iter().filter(|f| f.evidence["rule"] == "growing_deviation").collect()
    }

    fn disagreements(out: &CheckOutput) -> Vec<&Finding> {
        out.findings.iter().filter(|f| f.evidence["rule"] != "growing_deviation").collect()
    }

    #[test]
    fn sis_discrepancy_sets_the_tolerance() {
        // A designed 0.9 bar offset on a pair: the SIS limit of 1.0 accepts it, 0.5 flags it.
        let a = sensor("pt-a", 1, 1.0, |_| 0.0);
        let b = sensor("pt-b", 2, 1.0, |_| 0.9);
        let ok = run(&[&a, &b], serde_json::json!({"sis_discrepancy": 1.0}));
        assert!(ok.findings.is_empty(), "{:?}", ok.findings);
        let out = run(&[&a, &b], serde_json::json!({"sis_discrepancy": 0.5}));
        let ds = disagreements(&out);
        assert_eq!(ds.len(), 1, "{:?}", out.findings);
        assert_eq!(ds[0].evidence["tolerance_source"], "sis");
        assert_eq!(ds[0].evidence["tolerance"], 0.5);
        assert!(growth(&out).is_empty(), "a constant offset is no growing deviation");
        // An explicit `tolerance` still wins over the SIS limit.
        let out = run(&[&a, &b], serde_json::json!({"sis_discrepancy": 0.5, "tolerance": 1.0}));
        assert!(out.findings.is_empty(), "{:?}", out.findings);
    }

    #[test]
    fn sis_discrepancy_leaves_room_for_tolerance() {
        // 2oo3 with one meter designed 0.4 bar off: the SIS limit of 0.5 accepts it and an
        // explicit tolerance of 0.2 still flags it.
        let a = sensor("pt-101a", 1, 1.0, |_| 0.0);
        let b = sensor("pt-101b", 2, 1.0, |_| 0.0);
        let c = sensor("pt-101c", 3, 1.0, |_| 0.4);
        let out = run(&[&a, &b, &c], serde_json::json!({"sis_discrepancy": 0.5}));
        assert!(out.findings.is_empty(), "{:?}", out.findings);
        let out = run(&[&a, &b, &c], serde_json::json!({"sis_discrepancy": 0.5, "tolerance": 0.2}));
        let ds = disagreements(&out);
        assert_eq!(ds.len(), 1, "{:?}", out.findings);
        assert_eq!(ds[0].evidence["suspect"], "pt-101c");
        assert_eq!(ds[0].evidence["tolerance_source"], "param");
    }

    #[test]
    fn growing_channel_flagged_before_the_limit() {
        // PT-101C drifts 0.5 bar per day toward the SIS discrepancy of 1.2 bar: it crosses the
        // limit at 1.2 / 0.5 = 2.4 days, and the growth is reported while still below it.
        let a = sensor_days("pt-101a", 1, 4, |_| 0.0);
        let b = sensor_days("pt-101b", 2, 4, |_| 0.0);
        let c = sensor_days("pt-101c", 3, 4, |i| 0.5 * i as f64 / 1440.0);
        let out = run(&[&a, &b, &c], serde_json::json!({"sis_discrepancy": 1.2}));
        let gs = growth(&out);
        assert_eq!(gs.len(), 1, "{:?}", out.findings);
        let g = gs[0];
        assert_eq!(g.series_id, "pt-101c");
        assert_eq!(g.evidence["suspect"], "pt-101c");
        assert_eq!(g.evidence["tolerance_source"], "sis");
        assert_eq!(g.severity, Severity::Medium);
        assert_eq!(g.evidence["growth_source"], "fraction");
        assert!(g.evidence["growth"].as_f64().unwrap() >= 0.3, "{}", g.evidence);
        assert!(g.window.duration() >= 12 * 60 * NS_PER_MIN, "window {}", g.window.duration());
        assert!(
            g.summary.starts_with("PT-101C drifts from PT-101A/PT-101B: deviation grows by"),
            "{}",
            g.summary
        );
        let ds = disagreements(&out);
        assert!(!ds.is_empty(), "{:?}", out.findings);
        assert!(ds.iter().all(|f| f.evidence["suspect"] == "pt-101c" && f.severity == Severity::High));
        // Reported before it crosses the limit the SIS trips at (day 2.4 = minute 3456).
        assert!(
            g.window.end <= ds[0].window.start,
            "growth {:?} vs disagreement {:?}",
            g.window,
            ds[0].window
        );
        let expect = T0 + 3456 * NS_PER_MIN;
        assert!(g.window.end <= expect, "the growth is reported before the crossing time");
        assert!(ds[0].window.start >= expect, "crossing at {}", ds[0].window.start);
        // growth_severity sets the severity of the growing finding.
        let out = run(&[&a, &b, &c], serde_json::json!({"sis_discrepancy": 1.2, "growth_severity": "high"}));
        assert_eq!(growth(&out)[0].severity, Severity::High);
    }

    #[test]
    fn growth_ignores_a_stretch_with_a_missing_member() {
        // Three members, one out of service (all NaN) and another drifting: with two values
        // the bin median is the upper one, so the healthy lower member would carry the whole
        // difference and be named suspect. The stretch is left out of the growth fit instead.
        let a = sensor_days("pt-101a", 1, 4, |_| 0.0);
        let mut b = sensor_days("pt-101b", 2, 4, |_| 0.0);
        b.values.fill(f64::NAN);
        for sign in [1.0, -1.0] {
            let c = sensor_days("pt-101c", 3, 4, |i| sign * 0.8 * i as f64 / 1440.0);
            let out = run(&[&a, &b, &c], serde_json::json!({"sis_discrepancy": 1.2}));
            assert!(
                growth(&out).is_empty(),
                "sign {sign}: {:?}",
                growth(&out).iter().map(|f| (&f.series_id, &f.summary)).collect::<Vec<_>>()
            );
        }
    }

    #[test]
    fn growth_silent_on_healthy_meters() {
        let a = sensor_days("ft-a", 1, 3, |_| 0.0);
        let b = sensor_days("ft-b", 2, 3, |_| 0.0);
        let c = sensor_days("ft-c", 3, 3, |_| 0.0);
        let out = run(&[&a, &b, &c], serde_json::Value::Null);
        assert!(growth(&out).is_empty(), "{:?}", growth(&out));
        // A constant bias (not growing) is no growing deviation either.
        let biased = sensor_days("ft-d", 4, 3, |_| 0.4);
        let out = run(&[&a, &b, &biased], serde_json::json!({"tolerance": 1.0}));
        assert!(growth(&out).is_empty(), "{:?}", growth(&out));
    }

    #[test]
    fn growth_silent_on_a_daily_phase_difference() {
        // Two meters of a daily-cycling flow whose phases differ by half an hour: their
        // difference swings by the day and is no growing deviation.
        let meter = |id: &str, phase: f64| {
            let values = (0..N)
                .map(|i| 50.0 + 10.0 * ((i as f64 + phase) / 1440.0 * std::f64::consts::TAU).sin())
                .collect();
            let ts = (0..N as i64).map(|i| T0 + i * NS_PER_MIN).collect();
            SeriesFrame::with_default_quality(SeriesMeta::new(id), ts, values).unwrap()
        };
        let (a, b) = (meter("fq-a", 0.0), meter("fq-b", 30.0));
        let out = run(&[&a, &b], serde_json::Value::Null);
        assert!(growth(&out).is_empty(), "{:?}", growth(&out));
    }

    #[test]
    fn growth_of_a_pair_names_no_suspect() {
        // A pair whose difference grows by 0.5 bar per day past the SIS limit of 1.4 bar.
        let a = sensor_days("ft-1", 1, 4, |_| 0.0);
        let b = sensor_days("ft-2", 2, 4, |i| 0.5 * i as f64 / 1440.0);
        let out = run(&[&a, &b], serde_json::json!({"sis_discrepancy": 1.4}));
        let gs = growth(&out);
        assert_eq!(gs.len(), 1, "{:?}", out.findings);
        assert_eq!(gs[0].series_id, "ft-1");
        assert!(gs[0].evidence["suspect"].is_null());
        assert!(
            gs[0].summary.contains("drift apart") && gs[0].summary.ends_with("cannot tell which is off"),
            "{}",
            gs[0].summary
        );
        assert!(!disagreements(&out).is_empty());
    }

    #[test]
    fn growth_min_and_short_fit() {
        // 0.5 bar per day against a limit of 1.4 bar: a growth_min of 0.6 asks for more than
        // the drift gives, 0.4 flags it and says the limit is a param.
        let a = sensor_days("ft-1", 1, 4, |_| 0.0);
        let b = sensor_days("ft-2", 2, 4, |i| 0.5 * i as f64 / 1440.0);
        let quiet = run(&[&a, &b], serde_json::json!({"sis_discrepancy": 1.4, "growth_min": 0.6}));
        assert!(growth(&quiet).is_empty(), "{:?}", growth(&quiet));
        let out = run(&[&a, &b], serde_json::json!({"sis_discrepancy": 1.4, "growth_min": 0.4}));
        let gs = growth(&out);
        assert_eq!(gs.len(), 1, "{:?}", out.findings);
        assert_eq!(gs[0].evidence["growth_min"], 0.4);
        assert_eq!(gs[0].evidence["growth_source"], "param");
        // A quiet stretch shorter than half a growth window is not fitted: a fast drift
        // (3 bar per day) crosses 0.8 bar after 6.4 h and gives only the disagreement.
        let fast = sensor_days("ft-3", 3, 2, |i| 3.0 * i as f64 / 1440.0);
        let out = run(&[&a, &fast], serde_json::json!({"tolerance": 0.8}));
        assert!(growth(&out).is_empty(), "{:?}", growth(&out));
        assert!(!disagreements(&out).is_empty());
    }

    #[test]
    fn bad_growth_params_are_invalid() {
        let a = sensor("x", 1, 1.0, |_| 0.0);
        let b = sensor("y", 2, 1.0, |_| 0.0);
        let group = |params| SeriesGroup {
            id: "g".into(),
            name: "G".into(),
            kind: GroupKind::Redundant,
            members: ["x", "y"]
                .iter()
                .map(|s| GroupMember { series_id: s.to_string(), role: MemberRole::Member })
                .collect(),
            params,
        };
        let ctx = CheckContext::from_frame(&a);
        for (params, message) in [
            (serde_json::json!({"sis_discrepancy": 0.0}), "sis_discrepancy must be a positive"),
            (serde_json::json!({"sis_discrepancy": -1.0}), "sis_discrepancy must be a positive"),
            (serde_json::json!({"growth_window": "0s"}), "growth_window must be positive"),
            (serde_json::json!({"growth_window": "soon"}), "cannot parse duration"),
            (serde_json::json!({"growth_min": 0.0}), "growth_min must be a positive"),
        ] {
            let err =
                RedundantDisagreement::default().run(&[&a, &b], &group(params.clone()), &ctx).unwrap_err();
            assert!(
                matches!(err, Error::InvalidParams { .. })
                    && err.to_string().contains(message)
                    && err.to_string().contains("group g:"),
                "{params}: {err}"
            );
        }
    }
}
