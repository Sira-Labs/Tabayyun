//! `tby.quality_flags` — bad / uncertain / estimated flag share (catalogue #6).
//!
//! The "frozen good" cross-check (quality stays Good while the value is stuck) is emitted by
//! the engine when it correlates this check with `tby.flatline` findings; it is not
//! duplicated here. Since spec 076 the check also emits **sub-findings** for the raw OPC UA
//! status codes beside `uncertain`: `Good_LocalOverride` (manual override), `Good_Clamped`
//! (clamped at limit) and `Uncertain_*` (uncertain status), one finding per run of samples.

use super::{expected_interval, metric, run_window, runs_where, Check, CheckContext, CheckOutput};
use crate::error::Result;
use crate::finding::{Dimension, Finding, Severity};
use crate::frame::SeriesFrame;
use crate::quality::{opc_status_flag, Quality};
use serde::{Deserialize, Serialize};

pub const ID: &str = "tby.quality_flags";

#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(default)]
pub struct QualityFlags {
    pub max_bad: f64,
    pub max_uncertain: f64,
    pub max_estimated: f64,
    /// Cap on per-run sub-findings (spec 076); the rest is covered by the counts in each
    /// emitted sub-finding's evidence.
    pub max_run_findings: usize,
    pub severity: Severity,
}

impl Default for QualityFlags {
    fn default() -> Self {
        Self {
            max_bad: 0.01,
            max_uncertain: 0.05,
            max_estimated: 0.10,
            max_run_findings: 100,
            severity: Severity::High,
        }
    }
}

impl Check for QualityFlags {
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
        if n == 0 {
            return Ok(out);
        }
        let interval = expected_interval(&f, ctx).unwrap_or(1);
        let share = |q: Quality| f.quality.iter().filter(|x| **x == q).count() as f64 / n as f64;
        let (bad, uncertain, estimated) =
            (share(Quality::Bad), share(Quality::Uncertain), share(Quality::Estimated));
        out.metrics.push(metric(ID, &f, "bad_share", ctx.window.end, bad));
        out.metrics.push(metric(ID, &f, "uncertain_share", ctx.window.end, uncertain));
        out.metrics.push(metric(ID, &f, "estimated_share", ctx.window.end, estimated));

        for (q, s, limit, label, sev) in [
            (Quality::Bad, bad, self.max_bad, "bad", self.severity),
            (Quality::Uncertain, uncertain, self.max_uncertain, "uncertain", Severity::Medium),
            (Quality::Estimated, estimated, self.max_estimated, "estimated", Severity::Medium),
        ] {
            if s <= limit {
                continue;
            }
            let runs = runs_where(n, |i| f.quality[i] == q);
            for (i, (rs, re)) in runs.iter().enumerate() {
                if i >= self.max_run_findings {
                    break;
                }
                let w = run_window(&f, *rs, *re, interval);
                out.findings.push(Finding::new(
                    ID, &f.meta.id, Dimension::Validity, sev, w,
                    (re - rs) as f64 / n as f64,
                    format!("{} samples flagged {label} by the source ({:.1}% of the window, limit {:.1}%)",
                        re - rs, s * 100.0, limit * 100.0),
                    serde_json::json!({"quality": label, "run_samples": re - rs, "share": s, "limit": limit, "runs": runs.len()}),
                ));
            }
        }
        if let Some(codes) = &f.quality_code {
            if codes.len() == n {
                self.sub_findings(&f, codes, interval, &mut out);
            }
        }
        Ok(out)
    }
}

impl QualityFlags {
    /// One finding per contiguous run of samples whose raw status code carries a flag
    /// (spec 076), in time order, at most `max_run_findings` in the frame. Independent of the
    /// share thresholds; the counts in the evidence cover the whole window.
    fn sub_findings(&self, f: &SeriesFrame, codes: &[u32], interval: i64, out: &mut CheckOutput) {
        let n = f.len();
        let flags: Vec<Option<(&'static str, &'static str)>> =
            codes.iter().map(|c| opc_status_flag(*c).map(|s| (s.kind, s.label))).collect();
        let kind_index = |kind: &str| match kind {
            "manual_override" => 0,
            "clamped_at_limit" => 1,
            _ => 2,
        };
        // One pass: the runs in time order and, per kind, the number of runs and samples of
        // the whole window (capped runs still count in the evidence of the emitted ones).
        let mut runs: Vec<(usize, usize, &'static str, &'static str)> = Vec::new();
        let mut totals = [(0usize, 0usize); 3];
        let mut i = 0usize;
        while i < n {
            let Some((kind, label)) = flags[i] else {
                i += 1;
                continue;
            };
            let start = i;
            while i < n && flags[i].is_some_and(|(k, _)| k == kind) {
                i += 1;
            }
            runs.push((start, i, kind, label));
            let t = &mut totals[kind_index(kind)];
            t.0 += 1;
            t.1 += i - start;
        }
        for (start, end, kind, label) in runs.into_iter().take(self.max_run_findings) {
            let (runs, in_kind) = totals[kind_index(kind)];
            let run = end - start;
            let code = codes[start];
            let why = match kind {
                "manual_override" => "a hand-set value is not a measurement",
                "clamped_at_limit" => "clamped at a limit hides what the sensor read",
                _ => "the source itself marks the value uncertain",
            };
            out.findings.push(Finding::new(
                ID,
                &f.meta.id,
                Dimension::Validity,
                Severity::Medium,
                run_window(f, start, end, interval),
                run as f64 / n as f64,
                format!("{run} samples flagged '{label}' by the source status (0x{code:08X}): {why}"),
                serde_json::json!({
                    "sub": kind,
                    "label": label,
                    "status_code": code,
                    "quality": "uncertain",
                    "run_samples": run,
                    "runs": runs,
                    "share": in_kind as f64 / n as f64,
                }),
            ));
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::checks::testutil::*;
    use crate::synth::inject;

    #[test]
    fn flags_bad_share() {
        let mut f = base(1000);
        inject::quality(&mut f, 100, 20, Quality::Bad);
        let out = QualityFlags::default().run(&f, &ctx(&f)).unwrap();
        let fs = ids(&out, ID);
        assert_eq!(fs.len(), 1);
        assert_eq!(fs[0].evidence["quality"], "bad");
    }

    #[test]
    fn estimated_within_limit_is_metric_only() {
        let mut f = base(1000);
        inject::quality(&mut f, 100, 50, Quality::Estimated);
        let out = QualityFlags::default().run(&f, &ctx(&f)).unwrap();
        assert!(ids(&out, ID).is_empty());
        assert!(out.metrics.iter().any(|m| m.name == "estimated_share" && (m.value - 0.05).abs() < 1e-9));
    }

    fn sub_ids(out: &CheckOutput) -> Vec<&Finding> {
        out.findings.iter().filter(|f| f.check_id == ID && f.evidence.get("sub").is_some()).collect()
    }

    #[test]
    fn sub_findings_for_override_clamped_and_uncertain() {
        let mut f = base(1000);
        let n = f.len();
        let mut codes = vec![0u32; n];
        codes[100] = 0x0096_0000;
        codes[101] = 0x0096_0000;
        codes[200] = 0x0030_0200; // Good_Clamped | LimitHigh
        codes[400] = 0x4090_0000; // Uncertain_LastUsableValue
        codes[500] = 0x808B_0000; // Bad: no sub-finding
        codes[600] = 0x4091_0000; // Uncertain_SubstituteValue: estimated, no sub-finding
        f.quality_code = Some(codes);
        let out = QualityFlags::default().run(&f, &ctx(&f)).unwrap();
        let fs = sub_ids(&out);
        assert_eq!(fs.len(), 3, "{fs:?}");
        assert_eq!(fs[0].evidence["sub"], "manual_override");
        assert_eq!(fs[0].evidence["label"], "manual override");
        assert_eq!(fs[0].evidence["status_code"], 0x0096_0000u32);
        assert_eq!(fs[0].evidence["run_samples"], 2);
        assert_eq!(fs[0].evidence["runs"], 1);
        assert_eq!(fs[0].evidence["quality"], "uncertain");
        assert_eq!(fs[0].window.start, f.ts[100]);
        assert_eq!(fs[0].window.end, f.ts[102]);
        // Medium severity (0.3 weight) over the run's share of the window.
        assert!((fs[0].score_impact - 0.3 * 0.002).abs() < 1e-9);
        assert_eq!(fs[1].evidence["sub"], "clamped_at_limit");
        assert_eq!(fs[1].evidence["label"], "clamped at limit");
        assert_eq!(fs[1].evidence["status_code"], 0x0030_0200u32);
        assert_eq!(fs[1].evidence["run_samples"], 1);
        assert_eq!(fs[2].evidence["sub"], "uncertain");
        assert_eq!(fs[2].evidence["label"], "Uncertain_LastUsableValue");
        assert_eq!(fs[2].evidence["status_code"], 0x4090_0000u32);
        assert_eq!(fs[2].window.start, f.ts[400]);
        // Below the share thresholds: no share finding was added by these few samples.
        assert_eq!(ids(&out, ID).len(), 3);
    }

    #[test]
    fn sub_findings_split_runs_by_kind_and_count_their_kind() {
        let mut f = base(1000);
        let mut codes = vec![0u32; f.len()];
        codes[10] = 0x0096_0000;
        codes[11] = 0x0030_0000; // adjacent, another kind: two runs
        codes[20] = 0x0096_0000;
        codes[22] = 0x0096_0000; // an unflagged sample between: a second run of the same kind
        f.quality_code = Some(codes);
        let out = QualityFlags::default().run(&f, &ctx(&f)).unwrap();
        let fs = sub_ids(&out);
        assert_eq!(fs.len(), 4, "{fs:?}");
        let kinds: Vec<&str> = fs.iter().map(|x| x.evidence["sub"].as_str().unwrap()).collect();
        assert_eq!(kinds, ["manual_override", "clamped_at_limit", "manual_override", "manual_override"]);
        // Three manual-override runs (10, 20, 22) and one clamped run (11).
        assert_eq!(fs[0].evidence["runs"], 3);
        assert_eq!(fs[0].evidence["run_samples"], 1);
        assert_eq!(fs[2].evidence["runs"], 3);
        assert_eq!(fs[3].evidence["runs"], 3);
        assert_eq!(fs[1].evidence["runs"], 1);
        assert_eq!(fs[3].window.start, f.ts[22]);
        // A neighbouring sample is not part of a run.
        assert_eq!(fs[2].window.end, f.ts[21]);
    }

    #[test]
    fn sub_findings_respect_max_run_findings() {
        let mut f = base(1000);
        let mut codes = vec![0u32; f.len()];
        for i in 0..50 {
            codes[10 + i * 10] = 0x0096_0000;
        }
        f.quality_code = Some(codes);
        let check = QualityFlags { max_run_findings: 3, ..QualityFlags::default() };
        let out = check.run(&f, &ctx(&f)).unwrap();
        let fs = sub_ids(&out);
        assert_eq!(fs.len(), 3);
        // The counts of the emitted finding still cover every run of its kind.
        assert_eq!(fs[0].evidence["runs"], 50);
        assert!((fs[0].evidence["share"].as_f64().unwrap() - 0.05).abs() < 1e-9);
    }

    #[test]
    fn no_codes_and_unflagged_codes_give_no_sub_findings() {
        let plain = base(1000);
        let before = QualityFlags::default().run(&plain, &ctx(&plain)).unwrap();
        assert!(sub_ids(&before).is_empty());
        // Codes present, but only Good, Bad and SubstituteValue: the findings are those of a
        // frame without codes.
        let mut f = base(1000);
        let mut codes = vec![0u32; f.len()];
        codes[10] = 0x0000_0000;
        codes[20] = 0x0000_0200;
        codes[30] = 0x808B_0000;
        codes[40] = 0x4091_0000;
        f.quality_code = Some(codes);
        let out = QualityFlags::default().run(&f, &ctx(&f)).unwrap();
        assert!(sub_ids(&out).is_empty());
        assert_eq!(out.findings, before.findings);
        // No codes at all: unchanged as well.
        let zeros = plain.clone().with_quality_code(vec![0; plain.len()]).unwrap();
        let out = QualityFlags::default().run(&zeros, &ctx(&zeros)).unwrap();
        assert_eq!(out.findings, before.findings);
    }
}
