//! `tby.interpolation_artifacts` — perfectly linear runs that betray interpolation or
//! over-aggressive historian compression (catalogue #17).

use super::{compression_words, expected_interval, metric, run_window, Check, CheckContext, CheckOutput};
use crate::error::Result;
use crate::finding::{Dimension, Finding, Severity, Window};
use crate::frame::{Compression, SeriesFrame};
use crate::profile::{linear_runs, resolution};
use crate::time::format_duration;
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
    pub max_run_findings: usize,
    pub severity: Severity,
}

impl Default for InterpolationArtifacts {
    fn default() -> Self {
        Self { window: 6, max_share: 0.20, atol: None, max_run_findings: 200, severity: Severity::Medium }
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
        for (k, (s, e)) in runs.iter().enumerate() {
            if k >= self.max_run_findings {
                break;
            }
            let w = run_window(&f, *s, *e, interval);
            out.findings.push(Finding::new(
                ID, &f.meta.id, Dimension::Validity, self.severity, w,
                (e - s) as f64 / n as f64,
                format!("{} samples lie on a perfect straight line (interpolated or compressed, {:.0}% of the window is linear)", e - s, share * 100.0),
                serde_json::json!({"run_samples": e - s, "linear_share": share, "atol": atol, "window": self.window}),
            ));
        }
        // Spec 075, the compression rule: on a compressed series the findings above are
        // replaced by one of low severity that says what the compression explains.
        if let (Some(c), false) = (&compressed, out.findings.is_empty()) {
            let lines: Vec<Window> = runs.iter().map(|&(s, e)| run_window(&f, s, e, interval)).collect();
            out.findings = explained_by_compression(&f, c, &lines, share, atol).into_iter().collect();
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
    }

    #[test]
    fn noisy_signal_passes() {
        let f = base(1500);
        assert!(ids(&InterpolationArtifacts::default().run(&f, &ctx(&f)).unwrap(), ID).is_empty());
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
