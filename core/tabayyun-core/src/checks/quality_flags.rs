//! `tby.quality_flags` — bad / uncertain / estimated flag share (catalogue #6).
//!
//! The "frozen good" cross-check (quality stays Good while the value is stuck) is emitted by
//! the engine when it correlates this check with `tby.flatline` findings; it is not
//! duplicated here. Since spec 076 the check also emits **sub-findings** for the raw OPC UA
//! status codes beside `uncertain`: `Good_LocalOverride` (manual override), `Good_Clamped`
//! (clamped at limit) and `Uncertain_*` (uncertain status), one finding per run of samples.
//! Since spec 084 a series whose metadata names `status_codes: c37_118` has its
//! `quality_code` read as the IEEE C37.118.2 PMU STAT word: one sub-finding per run of samples
//! with a set STAT flag (`pmu_error`, `test_mode`, `sync_error`, `unlocked_time`,
//! `sorted_by_arrival`, `config_change`, `data_modified`).

use super::{expected_interval, metric, run_window, runs_where, Check, CheckContext, CheckOutput};
use crate::error::Result;
use crate::finding::{Dimension, Finding, Severity};
use crate::frame::{SeriesFrame, StatusCodes};
use crate::quality::{opc_status_flag, pmu_stat_flag, pmu_stat_quality, Quality, StatusFlag};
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
                match f.meta.status_codes.unwrap_or_default() {
                    StatusCodes::OpcUa => self.sub_findings(&f, codes, interval, &mut out),
                    StatusCodes::C37_118 => self.pmu_sub_findings(&f, codes, interval, &mut out),
                }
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

    /// The PMU STAT word sub-findings (spec 084): one finding per contiguous run of samples
    /// whose `quality_code` is a STAT word with a set flag, in time order, at most
    /// `max_run_findings` in the frame. A code above 0xFFFF is not a STAT word and gives no
    /// sub-finding. Independent of the share thresholds, as the OPC UA sub-findings are.
    fn pmu_sub_findings(&self, f: &SeriesFrame, codes: &[u32], interval: i64, out: &mut CheckOutput) {
        const PMU_KINDS: [&str; 7] = [
            "pmu_error",
            "test_mode",
            "sync_error",
            "unlocked_time",
            "sorted_by_arrival",
            "config_change",
            "data_modified",
        ];
        let n = f.len();
        let flags: Vec<Option<StatusFlag>> =
            codes.iter().map(|c| u16::try_from(*c).ok().and_then(pmu_stat_flag)).collect();
        let kind_index = |kind: &str| PMU_KINDS.iter().position(|k| *k == kind).unwrap_or(0);
        let mut runs: Vec<(usize, usize, &'static str, &'static str)> = Vec::new();
        let mut totals = [(0usize, 0usize); 7];
        let mut i = 0usize;
        while i < n {
            let Some(flag) = flags[i] else {
                i += 1;
                continue;
            };
            let start = i;
            while i < n && flags[i].is_some_and(|fl| fl.kind == flag.kind) {
                i += 1;
            }
            runs.push((start, i, flag.kind, flag.label));
            let t = &mut totals[kind_index(flag.kind)];
            t.0 += 1;
            t.1 += i - start;
        }
        for (start, end, kind, label) in runs.into_iter().take(self.max_run_findings) {
            let (runs, in_kind) = totals[kind_index(kind)];
            let run = end - start;
            let code = codes[start] as u16;
            let why = match kind {
                "pmu_error" => "the PMU reported an error and the values cannot be used",
                "test_mode" => "the PMU is in test mode and the values must not be used",
                "sync_error" => "the PMU is not in sync with a UTC-traceable time source",
                "unlocked_time" => "the time source was unlocked, so the timestamps may be off",
                "sorted_by_arrival" => "the timestamp was replaced by the arrival order",
                "config_change" => "the configuration changes within a minute",
                _ => "the data was modified downstream (PDC)",
            };
            out.findings.push(Finding::new(
                ID,
                &f.meta.id,
                Dimension::Validity,
                Severity::Medium,
                run_window(f, start, end, interval),
                run as f64 / n as f64,
                format!("{run} samples flagged '{label}' by the PMU STAT word (0x{code:04X}): {why}"),
                serde_json::json!({
                    "sub": kind,
                    "label": label,
                    "status_code": code,
                    "quality": quality_name(pmu_stat_quality(code)),
                    "protocol": "c37_118",
                    "run_samples": run,
                    "runs": runs,
                    "share": in_kind as f64 / n as f64,
                }),
            ));
        }
    }
}

/// The quality name as the API and the evidence use it.
fn quality_name(q: Quality) -> &'static str {
    match q {
        Quality::Good => "good",
        Quality::Uncertain => "uncertain",
        Quality::Bad => "bad",
        Quality::Estimated => "estimated",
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

    fn pmu_frame(n: usize) -> SeriesFrame {
        let mut f = base(n);
        f.meta.status_codes = Some(StatusCodes::C37_118);
        f
    }

    #[test]
    fn pmu_stat_sub_findings_from_codes() {
        let mut f = pmu_frame(1000);
        let mut codes = vec![0u32; f.len()];
        codes[100] = 0x2000; // sync error
        codes[101] = 0x2000;
        codes[102] = 0x2000;
        codes[200] = 0x8000; // test mode
        codes[300] = 0x0400; // configuration change (quality stays good)
        codes[400] = 0x0030; // unlocked for more than 1000 s
        codes[500] = 0x0010 | 0x1000; // unlocked 10-100 s, then arrived out of order
        codes[600] = 0x0000; // good
        codes[601] = 0x0801; // trigger bit and reason: no flag
        codes[700] = 0x0001_2000; // above 0xFFFF: not a STAT word
        f.quality_code = Some(codes);
        let out = QualityFlags::default().run(&f, &ctx(&f)).unwrap();
        let fs = sub_ids(&out);
        let subs: Vec<&str> = fs.iter().map(|x| x.evidence["sub"].as_str().unwrap()).collect();
        assert_eq!(
            subs,
            ["sync_error", "test_mode", "config_change", "unlocked_time", "unlocked_time"],
            "{fs:?}"
        );
        assert_eq!(fs[0].evidence["label"], "no time sync");
        assert_eq!(fs[0].evidence["status_code"], 0x2000u32);
        assert_eq!(fs[0].evidence["protocol"], "c37_118");
        assert_eq!(fs[0].evidence["quality"], "uncertain");
        assert_eq!(fs[0].evidence["run_samples"], 3);
        assert_eq!(fs[0].evidence["runs"], 1);
        assert_eq!(fs[0].window.start, f.ts[100]);
        assert_eq!(fs[0].window.end, f.ts[103]);
        assert_eq!(fs[1].evidence["quality"], "uncertain");
        assert_eq!(fs[2].evidence["quality"], "good");
        assert_eq!(fs[3].evidence["label"], "time unlocked over 1000 s");
        assert_eq!(fs[4].evidence["label"], "time unlocked 10–100 s");
        assert_eq!(fs[4].evidence["run_samples"], 1); // bit 12 ends nothing: same kind
                                                      // No share finding: three sync errors of 1000 are below 5 %.
        assert_eq!(ids(&out, ID).len(), 5);
    }

    #[test]
    fn pmu_stat_pmu_error_is_bad_and_carries_its_quality() {
        let mut f = pmu_frame(500);
        let mut codes = vec![0u32; f.len()];
        codes[10] = 0x4000; // PMU error
        codes[11] = 0x4000 | 0x0800; // with the trigger bit set
        codes[20] = 0xC000; // PMU error, do not use the values
        f.quality_code = Some(codes);
        let out = QualityFlags::default().run(&f, &ctx(&f)).unwrap();
        let fs = sub_ids(&out);
        assert_eq!(fs.len(), 2, "{fs:?}");
        assert_eq!(fs[0].evidence["sub"], "pmu_error");
        assert_eq!(fs[0].evidence["label"], "PMU error");
        assert_eq!(fs[0].evidence["quality"], "bad");
        assert_eq!(fs[0].evidence["run_samples"], 2);
        assert_eq!(fs[1].evidence["status_code"], 0xC000u32);
    }

    #[test]
    fn pmu_stat_runs_split_by_kind_and_are_capped() {
        let mut f = pmu_frame(1000);
        let mut codes = vec![0u32; f.len()];
        codes[10] = 0x2000; // sync error
        codes[11] = 0x0400; // adjacent config change: another kind, two runs
        codes[20] = 0x2000;
        codes[22] = 0x2000; // a good sample between: a second sync run
        f.quality_code = Some(codes);
        let out = QualityFlags::default().run(&f, &ctx(&f)).unwrap();
        let fs = sub_ids(&out);
        let subs: Vec<&str> = fs.iter().map(|x| x.evidence["sub"].as_str().unwrap()).collect();
        assert_eq!(subs, ["sync_error", "config_change", "sync_error", "sync_error"]);
        assert_eq!(fs[0].evidence["runs"], 3);
        // Two kinds in one word: the most severe one names the run (`sync_error` above the
        // configuration change), so a run of such words is one finding of that kind.
        let mut g = pmu_frame(500);
        let mut mixed = vec![0u32; g.len()];
        mixed[10] = 0x2400;
        g.quality_code = Some(mixed);
        let out = QualityFlags::default().run(&g, &ctx(&g)).unwrap();
        let fs = sub_ids(&out);
        assert_eq!(fs.len(), 1);
        assert_eq!(fs[0].evidence["sub"], "sync_error");

        let mut h = pmu_frame(1000);
        let mut many = vec![0u32; h.len()];
        for i in 0..50 {
            many[10 + i * 10] = 0x2000;
        }
        h.quality_code = Some(many);
        let check = QualityFlags { max_run_findings: 3, ..QualityFlags::default() };
        let out = check.run(&h, &ctx(&h)).unwrap();
        let fs = sub_ids(&out);
        assert_eq!(fs.len(), 3);
        assert_eq!(fs[0].evidence["runs"], 50);
    }

    #[test]
    fn pmu_codes_need_the_c37_118_metadata() {
        // The same words read as OPC UA codes carry no flag: no sub-finding.
        let mut f = base(1000);
        let mut codes = vec![0u32; f.len()];
        codes[100] = 0x2000;
        codes[200] = 0x8000;
        f.quality_code = Some(codes);
        let out = QualityFlags::default().run(&f, &ctx(&f)).unwrap();
        assert!(sub_ids(&out).is_empty());
        // A word with only trigger bits and reserved bits is no flag either.
        let mut g = pmu_frame(500);
        let mut clean = vec![0u32; g.len()];
        clean[10] = 0x080F;
        clean[20] = 0x090F;
        g.quality_code = Some(clean);
        let out = QualityFlags::default().run(&g, &ctx(&g)).unwrap();
        assert!(sub_ids(&out).is_empty());
    }
}
