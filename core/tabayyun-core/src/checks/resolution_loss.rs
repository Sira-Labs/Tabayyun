//! `tby.resolution_loss` — quantization / precision drop per segment (catalogue #16).

use super::{baseline, compression_words, metric, Check, CheckContext, CheckOutput};
use crate::error::Result;
use crate::finding::{Dimension, Finding, Severity, Window};
use crate::frame::{Compression, SeriesFrame};
use crate::profile::resolution;
use crate::time::NS_PER_DAY;
use serde::{Deserialize, Serialize};

pub const ID: &str = "tby.resolution_loss";

/// On a compressed series a segment whose smallest step is at most this many times the dead
/// band (the larger of CompDev and ExcDev) shows the dead band, not the instrument (spec 075).
pub const COMPRESSION_STEP_FACTOR: f64 = 2.0;

#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(default)]
pub struct ResolutionLoss {
    /// Segment length in ns over which distinct values and step size are measured.
    pub segment_ns: i64,
    /// Finding if a segment's distinct-value count per sample drops below this ratio of the baseline's.
    pub min_distinct_ratio: f64,
    /// Finding if a segment's smallest step is more than this factor above the baseline's.
    pub step_factor: f64,
    /// Segments with fewer samples than this are ignored.
    pub min_samples: usize,
    pub severity: Severity,
}

impl Default for ResolutionLoss {
    fn default() -> Self {
        Self {
            segment_ns: NS_PER_DAY,
            min_distinct_ratio: 0.2,
            step_factor: 5.0,
            min_samples: 50,
            severity: Severity::Medium,
        }
    }
}

impl Check for ResolutionLoss {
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
        if n < self.min_samples {
            return Ok(out);
        }
        let (profile, source) = baseline(ctx, &f);
        let base_density =
            if profile.n_finite > 0 { profile.distinct_values as f64 / profile.n_finite as f64 } else { 0.0 };
        let base_step = profile.resolution.unwrap_or(0.0);
        if base_density <= 0.0 {
            return Ok(out);
        }
        // Segment index from the exact elapsed time, as in `segments`.
        let (start, width) = (f.ts[0], self.segment_ns.max(1) as u64);
        let index = |t: i64| t.abs_diff(start) / width;
        let mut s = 0usize;
        while s < n {
            let k = index(f.ts[s]);
            let mut e = s + 1;
            while e < n && index(f.ts[e]) == k {
                e += 1;
            }
            let seg: Vec<f64> = f.values[s..e].iter().copied().filter(|v| v.is_finite()).collect();
            if seg.len() >= self.min_samples {
                let mut sorted = seg.clone();
                sorted.sort_by(|a, b| a.partial_cmp(b).unwrap());
                let distinct = 1 + sorted.windows(2).filter(|w| w[0] != w[1]).count();
                let density = distinct as f64 / seg.len() as f64;
                let step = resolution(&f.values[s..e]).unwrap_or(0.0);
                let w = Window::new(f.ts[s], f.ts[e - 1].saturating_add(1));
                let density_drop = density < self.min_distinct_ratio * base_density;
                // A larger step only counts when the segment actually sits on a grid of that
                // step; the raw minimum step of a noisy continuous signal grows with fewer
                // samples and is not evidence of quantization.
                let step_growth =
                    base_step > 0.0 && step > self.step_factor * base_step && on_grid(&seg, step);
                if density_drop || step_growth {
                    out.findings.push(Finding::new(
                        ID, &f.meta.id, Dimension::Validity, self.severity, w,
                        ctx.window.overlap_fraction(&w),
                        if density_drop {
                            format!("Only {distinct} distinct values in {} samples ({:.0}% of the usual variety)", seg.len(), 100.0 * density / base_density)
                        } else {
                            format!("Smallest step grew from {base_step:.6} to {step:.6} (resolution lost)")
                        },
                        serde_json::json!({"distinct": distinct, "samples": seg.len(), "density": density, "baseline_density": base_density,
                            "step": step, "baseline_step": base_step, "baseline": source}),
                    ));
                }
                out.metrics.push(metric(ID, &f, "distinct_density", w.end, density));
            }
            s = e;
        }
        // Spec 075, the compression rule: the segments whose step the dead band explains
        // give one finding of low severity together instead of one each.
        if let Some(c) = frame.meta.compression() {
            out.findings = within_dead_band(std::mem::take(&mut out.findings), c, ctx);
        }
        Ok(out)
    }
}

/// The findings of a compressed series (spec 075): those whose observed smallest step
/// (`evidence.step`) is coarser than [`COMPRESSION_STEP_FACTOR`] times the dead band stay as
/// they are; the others are what the dead band does to a quiet signal and are replaced by one
/// finding of low severity over them, placed last.
fn within_dead_band(findings: Vec<Finding>, c: &Compression, ctx: &CheckContext) -> Vec<Finding> {
    let Some(dead_band) = c.dead_band() else {
        return findings;
    };
    let limit = COMPRESSION_STEP_FACTOR * dead_band;
    let step_of = |f: &Finding| f.evidence.get("step").and_then(serde_json::Value::as_f64);
    let (explained, mut kept): (Vec<Finding>, Vec<Finding>) =
        findings.into_iter().partition(|f| step_of(f).is_some_and(|step| step <= limit));
    let (Some(first), Some(last)) = (explained.first(), explained.last()) else {
        return kept;
    };
    let w = Window::new(first.window.start, last.window.end);
    let largest_step = explained.iter().filter_map(step_of).fold(0.0, f64::max);
    let affected: f64 = explained.iter().map(|f| ctx.window.overlap_fraction(&f.window)).sum();
    let name = if c.exc_dev.is_some_and(|d| d >= dead_band) && c.comp_dev.is_none_or(|d| d < dead_band) {
        "ExcDev"
    } else {
        "CompDev"
    };
    let segments =
        if explained.len() == 1 { "1 segment".to_string() } else { format!("{} segments", explained.len()) };
    kept.push(Finding::new(
        ID,
        &first.series_id,
        Dimension::Validity,
        Severity::Low,
        w,
        affected,
        format!(
            "{segments} with few distinct values or a coarser step (largest step {largest_step}) on a \
             compressed series ({}): the step is {name}'s, not the instrument's",
            compression_words(c)
        ),
        serde_json::json!({
            "explained_by_compression": true, "compression": c, "segments": explained.len(),
            "largest_step": largest_step, "dead_band": dead_band, "step_factor": COMPRESSION_STEP_FACTOR,
        }),
    ));
    kept
}

/// True when at least 99 % of `values` are integer multiples of `step` (within 1e-6·step).
fn on_grid(values: &[f64], step: f64) -> bool {
    if step <= 0.0 || values.is_empty() {
        return false;
    }
    let tol = step * 1e-6;
    let hits = values.iter().filter(|v| ((*v / step).round() * step - *v).abs() <= tol).count();
    hits as f64 / values.len() as f64 >= 0.99
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::checks::testutil::*;
    use crate::Profile;

    #[test]
    fn rounded_day_is_flagged() {
        let profile = Profile::compute(&base(3 * 1440));
        let mut f = base(3 * 1440);
        for v in f.values.iter_mut().skip(2880) {
            *v = (*v / 5.0).round() * 5.0; // last day quantised to 5 units
        }
        let c = ctx(&f).with_profile(profile);
        let out = ResolutionLoss::default().run(&f, &c).unwrap();
        let fs = ids(&out, ID);
        assert_eq!(fs.len(), 1, "{:?}", out.findings);
    }

    #[test]
    fn clean_passes() {
        let f = base(3 * 1440);
        assert!(ids(&ResolutionLoss::default().run(&f, &ctx(&f)).unwrap(), ID).is_empty());
    }

    const DAY: usize = 1440;

    /// Four days checked against a clean baseline, the third rounded to `third` and the
    /// fourth to `fourth` (0: left as it is).
    fn rounded_days(third: f64, fourth: f64) -> (SeriesFrame, CheckContext) {
        let profile = Profile::compute(&base(4 * DAY));
        let mut f = base(4 * DAY);
        for (day, step) in [(2, third), (3, fourth)] {
            if step > 0.0 {
                for v in &mut f.values[day * DAY..(day + 1) * DAY] {
                    *v = (*v / step).round() * step;
                }
            }
        }
        let c = ctx(&f).with_profile(profile);
        (f, c)
    }

    fn compression(exc_dev: Option<f64>, comp_dev: Option<f64>) -> Option<Compression> {
        Some(Compression { exc_dev, comp_dev, comp_max_ns: None })
    }

    #[test]
    fn a_step_within_the_dead_band_is_explained_by_the_compression() {
        // Two days on a grid of 0.5 on a tag with CompDev 0.25: the step is at most twice it.
        let (mut f, c) = rounded_days(0.5, 0.5);
        let plain = ResolutionLoss::default().run(&f, &c).unwrap();
        assert_eq!(ids(&plain, ID).len(), 2, "{:?}", plain.findings);
        f.meta.compression = compression(Some(0.1), Some(0.25));
        let out = ResolutionLoss::default().run(&f, &c).unwrap();
        let fs = ids(&out, ID);
        assert_eq!(fs.len(), 1, "{:?}", out.findings);
        assert_eq!(fs[0].severity, Severity::Low);
        assert_eq!((fs[0].window.start, fs[0].window.end), (f.ts[2 * DAY], f.ts[4 * DAY - 1] + 1));
        assert_eq!(
            fs[0].evidence,
            serde_json::json!({
                "explained_by_compression": true, "segments": 2, "largest_step": 0.5, "dead_band": 0.25,
                "step_factor": 2.0,
                "compression": {"exc_dev": 0.1, "comp_dev": 0.25, "comp_max_ns": null},
            })
        );
        assert_eq!(
            fs[0].summary,
            "2 segments with few distinct values or a coarser step (largest step 0.5) on a compressed series \
             (CompDev 0.25, ExcDev 0.1): the step is CompDev's, not the instrument's"
        );
        // Two of four days at low weight.
        assert!((fs[0].score_impact - 0.1 * 0.5).abs() < 1e-3, "{}", fs[0].score_impact);
        assert_eq!(out.metrics, plain.metrics);
    }

    #[test]
    fn a_step_coarser_than_the_dead_band_is_reported_as_before() {
        // A grid of 5 on a tag with CompDev 0.2: the compression does not explain it.
        let (mut f, c) = rounded_days(0.0, 5.0);
        let plain = ResolutionLoss::default().run(&f, &c).unwrap();
        assert_eq!(ids(&plain, ID).len(), 1, "{:?}", plain.findings);
        f.meta.compression = compression(Some(0.1), Some(0.2));
        assert_eq!(ResolutionLoss::default().run(&f, &c).unwrap(), plain);
        // Exactly twice the dead band is still the dead band's step; just below it is not.
        f.meta.compression = compression(None, Some(2.5));
        let out = ResolutionLoss::default().run(&f, &c).unwrap();
        assert_eq!(ids(&out, ID).iter().map(|f| f.severity).collect::<Vec<_>>(), [Severity::Low]);
        f.meta.compression = compression(None, Some(2.49));
        assert_eq!(ResolutionLoss::default().run(&f, &c).unwrap(), plain);
    }

    #[test]
    fn explained_and_unexplained_segments_are_told_apart() {
        // The third day on a grid of 0.5 (the dead band's), the fourth on a grid of 5.
        let (mut f, c) = rounded_days(0.5, 5.0);
        let plain = ResolutionLoss::default().run(&f, &c).unwrap();
        assert_eq!(ids(&plain, ID).len(), 2, "{:?}", plain.findings);
        f.meta.compression = compression(None, Some(0.3));
        let out = ResolutionLoss::default().run(&f, &c).unwrap();
        let fs = ids(&out, ID);
        assert_eq!(fs.len(), 2, "{:?}", out.findings);
        assert_eq!(fs[0], &plain.findings[1]);
        assert_eq!(fs[1].severity, Severity::Low);
        assert_eq!(fs[1].window, plain.findings[0].window);
        assert_eq!(
            (&fs[1].evidence["segments"], &fs[1].evidence["largest_step"]),
            (&serde_json::json!(1), &serde_json::json!(0.5))
        );
        assert!(fs[1].summary.starts_with("1 segment with "), "{}", fs[1].summary);
    }

    #[test]
    fn exc_dev_alone_explains_a_resolution_step() {
        // No archive compression, an interface dead band of 0.3: the step is ExcDev's.
        let (mut f, c) = rounded_days(0.5, 0.0);
        f.meta.compression = compression(Some(0.3), None);
        let out = ResolutionLoss::default().run(&f, &c).unwrap();
        let fs = ids(&out, ID);
        assert_eq!(fs.len(), 1, "{:?}", out.findings);
        assert_eq!(fs[0].severity, Severity::Low);
        assert_eq!(fs[0].evidence["dead_band"], 0.3);
        assert!(
            fs[0].summary.ends_with("(ExcDev 0.3): the step is ExcDev's, not the instrument's"),
            "{}",
            fs[0].summary
        );
        // The larger of the two is the dead band, whichever it is.
        f.meta.compression = compression(Some(0.3), Some(0.1));
        let out = ResolutionLoss::default().run(&f, &c).unwrap();
        assert!(out.findings[0].summary.ends_with("the step is ExcDev's, not the instrument's"));
        f.meta.compression = compression(Some(0.1), Some(0.3));
        let out = ResolutionLoss::default().run(&f, &c).unwrap();
        assert!(out.findings[0].summary.ends_with("the step is CompDev's, not the instrument's"));
    }
}
