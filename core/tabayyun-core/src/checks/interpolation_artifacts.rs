//! `tby.interpolation_artifacts` — perfectly linear runs that betray interpolation or
//! over-aggressive historian compression (catalogue #17).
//!
//! Linear runs that sit close together are one episode finding (ADR-0011, spec 074); a series
//! with more episodes than `max_findings` reports one low summary finding with the count and
//! the largest episodes in evidence. On a compressed series (spec 075, ADR-0031) the linear
//! runs are what retrieval draws between archived points: one low finding says so.

use super::{
    compression_words, duration_param, expected_interval, metric, run_window, Check, CheckContext,
    CheckOutput,
};
use crate::error::{Error, Result};
use crate::finding::{Dimension, Finding, Severity, Window};
use crate::frame::{Compression, SeriesFrame};
use crate::profile::{linear_runs, resolution};
use crate::time::{format_duration, NS_PER_HOUR};
use serde::{Deserialize, Serialize};

pub const ID: &str = "tby.interpolation_artifacts";

#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(default)]
pub struct InterpolationArtifacts {
    /// Minimum consecutive samples on a straight line.
    pub window: usize,
    /// Share of samples in linear runs above which findings are raised.
    pub max_share: f64,
    /// Tolerance on the second difference; `None` = half the series resolution.
    pub atol: Option<f64>,
    /// Linear runs closer than this become one episode ("auto" = max(1 h, 10 × interval)).
    pub merge_gap: String,
    /// More episodes than this collapse into one summary finding for the whole window.
    pub max_findings: usize,
    /// Episodes listed in a summary finding (the largest first).
    pub max_listed: usize,
    pub severity: Severity,
}

impl Default for InterpolationArtifacts {
    fn default() -> Self {
        Self {
            window: 6,
            max_share: 0.20,
            atol: None,
            merge_gap: "auto".into(),
            max_findings: 5,
            max_listed: 10,
            severity: Severity::Medium,
        }
    }
}

/// One episode of linear runs: the runs that sit within `merge_gap` of each other.
#[derive(Debug, Clone)]
struct Episode {
    window: Window,
    samples: usize,
    runs: usize,
}

impl InterpolationArtifacts {
    /// Parameters as the check is built (`Error::InvalidParams` naming the check otherwise).
    pub(crate) fn validate(&self) -> Result<()> {
        let invalid = |reason: &str| Error::InvalidParams { check: ID.into(), reason: reason.into() };
        if self.window < 3 {
            return Err(invalid("window must be at least 3"));
        }
        if !(self.max_share.is_finite() && self.max_share > 0.0 && self.max_share <= 1.0) {
            return Err(invalid("max_share must be a finite number above 0 and at most 1"));
        }
        if let Some(atol) = self.atol {
            if !(atol.is_finite() && atol > 0.0) {
                return Err(invalid("atol must be a finite number above 0"));
            }
        }
        if self.merge_gap != "auto" {
            duration_param(ID, "merge_gap", &self.merge_gap)?;
        }
        if self.max_findings == 0 {
            return Err(invalid("max_findings must be at least 1"));
        }
        if self.max_listed == 0 {
            return Err(invalid("max_listed must be at least 1"));
        }
        Ok(())
    }
}

impl Check for InterpolationArtifacts {
    fn id(&self) -> &'static str {
        ID
    }
    fn dimension(&self) -> Dimension {
        Dimension::Validity
    }
    fn default_severity(&self) -> Severity {
        self.severity
    }

    fn run(&self, frame: &SeriesFrame, ctx: &CheckContext) -> Result<CheckOutput> {
        let mut out = CheckOutput::default();
        let (f, _) = frame.normalized();
        let n = f.len();
        if n < self.window {
            return Ok(out);
        }
        let interval = expected_interval(&f, ctx).unwrap_or(1);
        let merge_gap = if self.merge_gap == "auto" {
            interval.saturating_mul(10).max(NS_PER_HOUR)
        } else {
            duration_param(ID, "merge_gap", &self.merge_gap)?
        };
        let atol = self
            .atol
            .or(frame.meta.resolution.map(|r| r / 2.0))
            .or(resolution(&f.values).map(|r| r / 2.0))
            .unwrap_or(1e-9);
        let runs = linear_runs(&f.values, self.window, atol);
        let total: usize = runs.iter().map(|(s, e)| e - s).sum();
        let share = total as f64 / n as f64;
        out.metrics.push(metric(ID, &f, "linear_share", ctx.window.end, share));
        // Spec 075: decided once; a swinging-door deviation above 0 makes the series compressed.
        let compressed = frame.meta.compression().filter(|c| c.swinging_door().is_some()).copied();
        if compressed.is_some() {
            out.metrics.push(metric(ID, &f, "compression_linear_share", ctx.window.end, share));
        }
        if share <= self.max_share {
            return Ok(out);
        }
        // Spec 075, the compression rule: on a compressed series the findings below are
        // replaced by one of low severity that says what the compression explains.
        if let Some(c) = &compressed {
            let lines: Vec<Window> = runs.iter().map(|&(s, e)| run_window(&f, s, e, interval)).collect();
            out.findings = explained_by_compression(&f, c, &lines, share, atol).into_iter().collect();
            return Ok(out);
        }
        // Runs in time order; a run joins the episode when it starts within `merge_gap` of the
        // episode's end. `linear_runs` scans the samples in order, so the runs are sorted.
        let mut episodes: Vec<Episode> = Vec::new();
        for &(s, e) in &runs {
            let w = run_window(&f, s, e, interval);
            match episodes.last_mut() {
                Some(last) if w.start <= last.window.end.saturating_add(merge_gap) => {
                    last.window.end = last.window.end.max(w.end);
                    last.samples += e - s;
                    last.runs += 1;
                }
                _ => episodes.push(Episode { window: w, samples: e - s, runs: 1 }),
            }
        }
        if episodes.len() > self.max_findings {
            let w = Window::new(episodes[0].window.start, episodes.last().unwrap().window.end);
            let mut ranked: Vec<&Episode> = episodes.iter().collect();
            ranked.sort_by(|a, b| b.samples.cmp(&a.samples).then(a.window.start.cmp(&b.window.start)));
            let largest = ranked
                .iter()
                .take(self.max_listed)
                .map(|ep| {
                    serde_json::json!({"samples": ep.samples, "runs": ep.runs, "from": ep.window.start, "to": ep.window.end})
                })
                .collect::<Vec<_>>();
            let top_episode = ranked[0];
            let holds = if top_episode.runs == 1 {
                format!("the largest episode holds {} linear samples", top_episode.samples)
            } else {
                format!(
                    "the largest episode holds {} linear samples in {} runs",
                    top_episode.samples, top_episode.runs
                )
            };
            out.findings.push(Finding::new(
                ID,
                &f.meta.id,
                Dimension::Validity,
                Severity::Low,
                w,
                // ADR-0011: the score impact of an episode is the sum of its parts, so the
                // affected fraction is the share of samples in linear runs, never the span.
                total as f64 / n as f64,
                format!(
                    "Interpolation or compression artifacts throughout: {} linear runs in {} episodes cover {:.0}% of the window ({holds}); episodes are not listed individually",
                    runs.len(),
                    episodes.len(),
                    share * 100.0,
                ),
                serde_json::json!({
                    "summary_of": episodes.len(), "runs": runs.len(), "samples": total,
                    "linear_share": share, "merge_gap_ns": merge_gap, "max_findings": self.max_findings,
                    "max_listed": self.max_listed, "atol": atol, "window": self.window,
                    "largest_episodes": largest,
                }),
            ));
            return Ok(out);
        }
        for ep in &episodes {
            let summary = if ep.runs == 1 {
                format!(
                    "{} samples lie on a perfect straight line over {} (interpolated or compressed, {:.0}% of the window is linear)",
                    ep.samples,
                    format_duration(ep.window.duration()),
                    share * 100.0
                )
            } else {
                format!(
                    "{} samples in {} linear runs spanning {}; each run lies on its own perfect straight line (interpolated or compressed, {:.0}% of the window is linear)",
                    ep.samples,
                    ep.runs,
                    format_duration(ep.window.duration()),
                    share * 100.0
                )
            };
            out.findings.push(Finding::new(
                ID,
                &f.meta.id,
                Dimension::Validity,
                self.severity,
                ep.window,
                // ADR-0011: affected fraction is the sum of the episode's run shares; the window
                // may span the non-linear gaps between its runs.
                ep.samples as f64 / n as f64,
                summary,
                serde_json::json!({
                    "samples": ep.samples, "run_samples": ep.samples, "runs": ep.runs,
                    "duration_ns": ep.window.duration(), "from": ep.window.start, "to": ep.window.end,
                    "linear_share": share, "atol": atol, "window": self.window, "merge_gap_ns": merge_gap,
                }),
            ));
        }
        Ok(out)
    }
}

/// The one finding of a compressed series (spec 075): the linear runs are what retrieval
/// draws between archived points. `lines` are the windows of the runs, in time order.
fn explained_by_compression(
    f: &SeriesFrame,
    c: &Compression,
    lines: &[Window],
    share: f64,
    atol: f64,
) -> Option<Finding> {
    let (first, last) = (lines.first()?, lines.last()?);
    let longest = lines.iter().map(Window::duration).max().unwrap_or(0);
    let straight_lines = if lines.len() == 1 {
        "1 straight line".to_string()
    } else {
        format!("{} straight lines", lines.len())
    };
    Some(Finding::new(
        ID,
        &f.meta.id,
        Dimension::Validity,
        Severity::Low,
        Window::new(first.start, last.end),
        share,
        format!(
            "{:.0}% of the samples lie on {straight_lines} (the longest {}): on a compressed series ({}) \
             these are the lines retrieval draws between archived points, not interpolation faults",
            share * 100.0,
            format_duration(longest),
            compression_words(c)
        ),
        serde_json::json!({
            "explained_by_compression": true, "compression": c, "linear_share": share,
            "linear_runs": lines.len(), "longest_run_ns": longest, "atol": atol,
        }),
    ))
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::checks::testutil::*;

    /// Replace `values[from..from + len]` by a straight line between its endpoints.
    fn line(f: &mut SeriesFrame, from: usize, len: usize) {
        let (a, b) = (f.values[from], f.values[from + len]);
        for (k, v) in f.values[from..from + len].iter_mut().enumerate() {
            *v = a + (b - a) * k as f64 / len as f64;
        }
    }

    /// `base(n)` with the samples of each `(from, to)` on the line between its ends.
    fn with_lines(n: usize, lines: &[(usize, usize)]) -> SeriesFrame {
        let mut f = base(n);
        for &(from, to) in lines {
            let (a, b) = (f.values[from], f.values[to]);
            for (k, v) in f.values[from..to].iter_mut().enumerate() {
                *v = a + (b - a) * k as f64 / (to - from) as f64;
            }
        }
        f
    }

    fn compression(exc_dev: Option<f64>, comp_dev: Option<f64>) -> Option<Compression> {
        Some(Compression { exc_dev, comp_dev, comp_max_ns: Some(8 * 3_600_000_000_000) })
    }

    #[test]
    fn interpolated_third_flagged() {
        let mut f = base(1500);
        // Replace samples 500..1000 with a linear interpolation between the endpoints.
        let (a, b) = (f.values[500], f.values[1000]);
        for (k, v) in f.values[500..1000].iter_mut().enumerate() {
            *v = a + (b - a) * k as f64 / 500.0;
        }
        let out = InterpolationArtifacts::default().run(&f, &ctx(&f)).unwrap();
        let fs = ids(&out, ID);
        assert_eq!(fs.len(), 1, "{:?}", out.findings);
        assert!(fs[0].evidence["run_samples"].as_u64().unwrap() >= 495);
        assert_eq!(fs[0].evidence["runs"], 1);
    }

    #[test]
    fn noisy_signal_passes() {
        let f = base(1500);
        assert!(ids(&InterpolationArtifacts::default().run(&f, &ctx(&f)).unwrap(), ID).is_empty());
    }

    #[test]
    fn two_runs_in_one_episode_give_one_finding() {
        let mut f = base(1440);
        line(&mut f, 100, 200);
        line(&mut f, 330, 200); // 30 samples (30 min) after the first run ends
        let out = InterpolationArtifacts::default().run(&f, &ctx(&f)).unwrap();
        let fs = ids(&out, ID);
        assert_eq!(fs.len(), 1, "{:?}", out.findings);
        assert_eq!(fs[0].evidence["runs"], 2);
        assert_eq!(
            fs[0].evidence["samples"].as_u64().unwrap(),
            fs[0].evidence["run_samples"].as_u64().unwrap()
        );
        assert!(fs[0].evidence["samples"].as_u64().unwrap() >= 395);
        // Runs are merged by gap, not by slope: the summary says each run is linear on its own.
        assert!(fs[0].summary.contains("in 2 linear runs spanning "), "{}", fs[0].summary);
        assert!(
            fs[0].summary.contains("; each run lies on its own perfect straight line ("),
            "{}",
            fs[0].summary
        );
        // The window spans the two runs and the gap between them, and the finding carries it.
        let (from, to) = (fs[0].evidence["from"].as_i64().unwrap(), fs[0].evidence["to"].as_i64().unwrap());
        assert_eq!(fs[0].window, Window::new(from, to));
        assert_eq!(fs[0].evidence["duration_ns"].as_i64().unwrap(), to - from);
        assert_eq!(from, f.ts[100]);
        assert_eq!(to, f.ts[531]);
        // ADR-0011: the score impact is the sum of the run shares, not the span of the window.
        let n = f.len();
        let samples = fs[0].evidence["samples"].as_u64().unwrap() as f64;
        let want = Severity::Medium.weight() * samples / n as f64;
        assert!((fs[0].score_impact - want).abs() < 1e-12, "{} vs {}", fs[0].score_impact, want);
        assert!(
            fs[0].score_impact < Severity::Medium.weight() * ctx(&f).window.overlap_fraction(&fs[0].window),
            "the gap must not count as affected"
        );
    }

    #[test]
    fn runs_a_day_apart_stay_two_findings() {
        let mut f = base(3 * 1440);
        line(&mut f, 100, 450);
        line(&mut f, 1540, 450); // a day later
        let out = InterpolationArtifacts::default().run(&f, &ctx(&f)).unwrap();
        let fs = ids(&out, ID);
        assert_eq!(fs.len(), 2, "{:?}", out.findings);
        assert!(fs.iter().all(|x| x.evidence["runs"] == 1));
    }

    #[test]
    fn merge_gap_zero_does_not_merge() {
        let mut f = base(1440);
        line(&mut f, 100, 200);
        line(&mut f, 330, 200);
        let c = InterpolationArtifacts { merge_gap: "0s".into(), ..InterpolationArtifacts::default() };
        let out = c.run(&f, &ctx(&f)).unwrap();
        let fs = ids(&out, ID);
        assert_eq!(fs.len(), 2, "{:?}", out.findings);
        assert!(fs.iter().all(|x| x.evidence["runs"] == 1));
    }

    #[test]
    fn more_episodes_than_max_findings_give_one_summary() {
        let mut f = base(12 * 1440);
        for d in 0..6 {
            line(&mut f, d * 1440 + 100, 600);
        }
        let out = InterpolationArtifacts::default().run(&f, &ctx(&f)).unwrap();
        let fs = ids(&out, ID);
        assert_eq!(fs.len(), 1, "{:?}", out.findings);
        assert_eq!(fs[0].severity, Severity::Low);
        assert_eq!(fs[0].evidence["summary_of"], 6);
        assert_eq!(fs[0].evidence["runs"], 6);
        assert!(fs[0].summary.contains("the largest episode holds "), "{}", fs[0].summary);
        assert!(fs[0].summary.contains(" linear samples)"), "{}", fs[0].summary);
        let listed = fs[0].evidence["largest_episodes"].as_array().unwrap();
        assert_eq!(listed.len(), 6);
        assert!(listed.windows(2).all(|w| w[0]["samples"].as_u64() >= w[1]["samples"].as_u64()));
        // The summary window spans the first episode's start to the last episode's end; the
        // affected fraction (and score impact) is the linear share, not the span.
        let first_from = listed[0]["from"].as_i64().unwrap();
        let last_to = listed[5]["to"].as_i64().unwrap();
        assert_eq!(fs[0].window, Window::new(first_from, last_to));
        assert_eq!(fs[0].window, Window::new(f.ts[100], f.ts[5 * 1440 + 701]));
        for (d, ep) in listed.iter().enumerate() {
            assert_eq!(ep["from"].as_i64().unwrap(), f.ts[d * 1440 + 100]);
            assert_eq!(ep["to"].as_i64().unwrap(), f.ts[d * 1440 + 701]);
        }
        let n = f.len();
        let total = fs[0].evidence["samples"].as_u64().unwrap() as f64;
        let want = Severity::Low.weight() * total / n as f64;
        assert!((fs[0].score_impact - want).abs() < 1e-12, "{} vs {}", fs[0].score_impact, want);
        // A larger max_findings lists the episodes instead.
        let c = InterpolationArtifacts { max_findings: 10, ..InterpolationArtifacts::default() };
        let listing = c.run(&f, &ctx(&f)).unwrap();
        let listed_eps = ids(&listing, ID);
        assert_eq!(listed_eps.len(), 6, "{listed_eps:?}");
    }

    #[test]
    fn max_listed_limits_the_summary() {
        let mut f = base(12 * 1440);
        for d in 0..6 {
            line(&mut f, d * 1440 + 100, 600);
        }
        let c = InterpolationArtifacts { max_listed: 3, ..InterpolationArtifacts::default() };
        let out = c.run(&f, &ctx(&f)).unwrap();
        let fs = ids(&out, ID);
        assert_eq!(fs.len(), 1, "{:?}", out.findings);
        assert_eq!(fs[0].evidence["largest_episodes"].as_array().unwrap().len(), 3);
    }

    #[test]
    fn forty_three_stretches_are_few_findings() {
        let mut f = base(10 * 1440);
        // 43 straight stretches: one per slot of 320 samples over the ten days.
        for k in 0..43 {
            line(&mut f, k * 320 + 20, 120);
        }
        let out = InterpolationArtifacts::default().run(&f, &ctx(&f)).unwrap();
        let fs = ids(&out, ID);
        assert!(!fs.is_empty());
        assert!(fs.len() <= 5, "{} findings", fs.len());
    }

    #[test]
    fn the_share_gate_still_holds() {
        let mut f = base(1440);
        line(&mut f, 100, 100); // 100 of 1440 samples: 7 %, under max_share
        let out = InterpolationArtifacts::default().run(&f, &ctx(&f)).unwrap();
        assert!(ids(&out, ID).is_empty(), "{:?}", out.findings);
        let share = out.metrics.iter().find(|m| m.name == "linear_share").unwrap().value;
        assert!(share < 0.2, "share {share}");
    }

    #[test]
    fn linear_runs_on_a_compressed_series_give_one_low_finding() {
        let mut f = with_lines(1500, &[(100, 400), (500, 1000), (1100, 1200)]);
        let plain = InterpolationArtifacts::default().run(&f, &ctx(&f)).unwrap();
        assert_eq!(ids(&plain, ID).len(), 3, "{:?}", plain.findings);
        f.meta.compression = compression(Some(0.1), Some(0.2));
        let out = InterpolationArtifacts::default().run(&f, &ctx(&f)).unwrap();
        let fs = ids(&out, ID);
        assert_eq!(fs.len(), 1, "{:?}", out.findings);
        assert_eq!(fs[0].severity, Severity::Low);
        // From the start of the first line to the end of the last.
        assert_eq!(
            (fs[0].window.start, fs[0].window.end),
            (plain.findings[0].window.start, plain.findings[2].window.end)
        );
        let share = plain.metrics[0].value;
        assert!(share > 0.59 && share < 0.61, "{share}");
        assert_eq!(fs[0].evidence["explained_by_compression"], true);
        assert_eq!(fs[0].evidence["linear_runs"], 3);
        assert_eq!(fs[0].evidence["linear_share"], share);
        assert_eq!(fs[0].evidence["longest_run_ns"], plain.findings[1].window.duration());
        assert_eq!(
            fs[0].evidence["compression"],
            serde_json::json!({"exc_dev": 0.1, "comp_dev": 0.2, "comp_max_ns": 28_800_000_000_000i64})
        );
        assert!(fs[0].evidence["atol"].as_f64().unwrap() > 0.0);
        assert_eq!(
            fs[0].summary,
            format!(
                "60% of the samples lie on 3 straight lines (the longest {}): on a compressed series \
                 (CompDev 0.2, ExcDev 0.1, CompMax 8h) these are the lines retrieval draws between archived \
                 points, not interpolation faults",
                format_duration(plain.findings[1].window.duration())
            )
        );
        assert!((fs[0].score_impact - 0.1 * share).abs() < 1e-12);
        // The existing metric stays, and the share is reported under its own name too.
        let metrics: Vec<(&str, f64)> = out.metrics.iter().map(|m| (m.name.as_str(), m.value)).collect();
        assert_eq!(metrics, [("linear_share", share), ("compression_linear_share", share)]);
    }

    #[test]
    fn an_interface_dead_band_alone_does_not_explain_linear_runs() {
        // ExcDev drops samples; only the archive's swinging door (CompDev) draws lines.
        let mut f = with_lines(1500, &[(500, 1000)]);
        let plain = InterpolationArtifacts::default().run(&f, &ctx(&f)).unwrap();
        for not_swinging in [compression(Some(0.1), None), compression(Some(0.1), Some(0.0))] {
            f.meta.compression = not_swinging;
            assert_eq!(InterpolationArtifacts::default().run(&f, &ctx(&f)).unwrap(), plain);
        }
        assert_eq!(ids(&plain, ID).len(), 1);
    }

    #[test]
    fn a_compressed_series_below_the_share_gives_no_finding_but_the_metric() {
        // 100 of 1500 samples on a line: the check would give nothing, so nothing is said.
        let mut f = with_lines(1500, &[(500, 600)]);
        f.meta.compression = compression(None, Some(0.2));
        let out = InterpolationArtifacts::default().run(&f, &ctx(&f)).unwrap();
        assert!(out.findings.is_empty(), "{:?}", out.findings);
        let names: Vec<&str> = out.metrics.iter().map(|m| m.name.as_str()).collect();
        assert_eq!(names, ["linear_share", "compression_linear_share"]);
        assert_eq!(out.metrics[0].value, out.metrics[1].value);
        assert!(out.metrics[0].value > 0.05 && out.metrics[0].value < 0.08);
    }
}
