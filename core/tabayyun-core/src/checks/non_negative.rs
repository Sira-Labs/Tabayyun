//! `tby.non_negative` — negative values for non-negative quantities (catalogue #11).

use super::{expected_interval, metric, run_window, runs_where, Check, CheckContext, CheckOutput};
use crate::error::{Error, Result};
use crate::finding::{Dimension, Finding, Severity};
use crate::frame::SeriesFrame;
use crate::profile::resolution;
use serde::{Deserialize, Serialize};

pub const ID: &str = "tby.non_negative";

#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(default)]
pub struct NonNegative {
    /// Values below `-tolerance` are findings; `None` = series resolution.
    pub tolerance: Option<f64>,
    /// Run even if metadata does not say the series is non-negative.
    pub force: bool,
    pub severity: Severity,
}

impl Default for NonNegative {
    fn default() -> Self {
        Self { tolerance: None, force: false, severity: Severity::High }
    }
}

impl Check for NonNegative {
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
        if !self.force && !frame.meta.is_non_negative() {
            return Err(Error::MissingMetadata { check: ID.into(), field: "non_negative (or unit)" });
        }
        let mut out = CheckOutput::default();
        let (f, _) = frame.normalized();
        let n = f.len();
        if n == 0 {
            return Ok(out);
        }
        let interval = expected_interval(&f, ctx).unwrap_or(1);
        let tol = self.tolerance.or(frame.meta.resolution).or_else(|| resolution(&f.values)).unwrap_or(0.0);
        // A negative sample inside a shut-in window of the well-state companion (spec 073) is
        // no finding and breaks a run, like a non-negative one.
        let runs =
            runs_where(n, |i| f.values[i].is_finite() && f.values[i] < -tol && !ctx.is_shut_in(f.ts[i]));
        let count: usize = runs.iter().map(|(s, e)| e - s).sum();
        out.metrics.push(metric(ID, &f, "negative_ratio", ctx.window.end, count as f64 / n as f64));
        if let Some(mask) = &ctx.shut_in {
            let masked = (0..n).filter(|&i| mask.contains(f.ts[i])).count();
            out.metrics.push(metric(ID, &f, "shut_in_fraction", ctx.window.end, masked as f64 / n as f64));
        }
        for (s, e) in runs {
            let w = run_window(&f, s, e, interval);
            let vmin = f.values[s..e].iter().cloned().fold(f64::INFINITY, f64::min);
            out.findings.push(Finding::new(
                ID,
                &f.meta.id,
                Dimension::Validity,
                self.severity,
                w,
                (e - s) as f64 / n as f64,
                format!("{} negative values (down to {}) for a non-negative quantity", e - s, vmin),
                serde_json::json!({"count": e - s, "min_observed": vmin, "tolerance": tol}),
            ));
        }
        Ok(out)
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::checks::testutil::*;
    use crate::synth::inject;

    #[test]
    fn flags_negative_flow() {
        let mut f = base(1000);
        f.meta.unit = Some("m3/h".into());
        inject::set(&mut f, 400, 3, -5.0);
        let out = NonNegative::default().run(&f, &ctx(&f)).unwrap();
        assert_eq!(ids(&out, ID).len(), 1);
    }

    #[test]
    fn skipped_without_metadata() {
        let f = base(100);
        assert!(matches!(NonNegative::default().run(&f, &ctx(&f)), Err(Error::MissingMetadata { .. })));
        assert!(NonNegative { force: true, ..Default::default() }.run(&f, &ctx(&f)).is_ok());
    }

    #[test]
    fn a_negative_inside_a_shut_in_window_is_left_out() {
        let mut f = base(1000);
        f.meta.unit = Some("m3/h".into());
        inject::set(&mut f, 400, 3, -5.0);
        assert_eq!(ids(&NonNegative::default().run(&f, &ctx(&f)).unwrap(), ID).len(), 1);
        // The well is closed from 6:35 to 6:50: the negative samples from 6:40 to 6:42 are
        // masked, the metric reports the masked share and no finding is left.
        let values: Vec<f64> =
            (0..f.len()).map(|i| if (395..=410).contains(&i) { 0.0 } else { 1.0 }).collect();
        let state = SeriesFrame::with_default_quality(
            crate::frame::SeriesMeta::new("well-state"),
            f.ts.clone(),
            values,
        )
        .unwrap();
        let mask = crate::checks::ShutIn::from_state(&state, 0.0, 5 * 60 * 1_000_000_000);
        assert_eq!(mask.windows(), [(f.ts[395], f.ts[411])]);
        let out = NonNegative::default().run(&f, &ctx(&f).with_shut_in(mask.clone())).unwrap();
        assert!(ids(&out, ID).is_empty(), "{:?}", out.findings);
        let share = out.metrics.iter().find(|m| m.name == "shut_in_fraction").unwrap().value;
        assert!((share - 16.0 / 1000.0).abs() < 1e-9, "{share}");
        // A negative outside the window is still reported: the mask only covers its own time.
        inject::set(&mut f, 600, 3, -5.0);
        let out = NonNegative::default().run(&f, &ctx(&f).with_shut_in(mask)).unwrap();
        let fs = ids(&out, ID);
        assert_eq!(fs.len(), 1, "{:?}", out.findings);
        assert_eq!(fs[0].evidence["count"], 3);
        assert_eq!(fs[0].window.start, f.ts[600]);
    }
}
