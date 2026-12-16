//! `tby.timestamp_integrity` — duplicate and out-of-order timestamps (catalogue #4).

use super::{metric, Check, CheckContext, CheckOutput};
use crate::error::Result;
use crate::finding::{Dimension, Finding, Severity};
use crate::frame::SeriesFrame;
use serde::{Deserialize, Serialize};

pub const ID: &str = "tby.timestamp_integrity";

#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(default)]
pub struct TimestampIntegrity {
    /// Exact duplicates (same ts, value and quality) are tolerated and only reported as a metric.
    pub allow_exact_duplicates: bool,
    /// Values closer than this at the same timestamp count as exact duplicates.
    pub conflict_tolerance: f64,
    pub max_examples: usize,
    pub severity: Severity,
}

impl Default for TimestampIntegrity {
    fn default() -> Self {
        Self {
            allow_exact_duplicates: true,
            conflict_tolerance: 0.0,
            max_examples: 20,
            severity: Severity::High,
        }
    }
}

/// Duplicate timestamps of a frame, each later sample judged against the first of its time.
#[derive(Debug, Default, PartialEq)]
struct Duplicates {
    exact: usize,
    conflicts: usize,
    /// `(sample, first sample of the same timestamp)` of the first conflicts in delivery
    /// order, at most `max_examples`.
    conflict_examples: Vec<(usize, usize)>,
}

impl TimestampIntegrity {
    /// Count the duplicates. `in_order` says that no timestamp is smaller than the one
    /// before it: equal timestamps are then neighbours and one pass finds them. Otherwise
    /// the samples are visited in time order through a stable index sort, which keeps the
    /// first delivery of a timestamp first.
    ///
    /// Until spec 050 this was a hash map from every timestamp to its first index: a table of
    /// more than a gigabyte for a year at 1 s and a cache miss per look-up, which made the
    /// check's time per sample grow seven-fold between a series of 35 000 samples and one of
    /// 31 million (`docs/performance.md`).
    fn duplicates(&self, frame: &SeriesFrame, in_order: bool) -> Duplicates {
        let mut d = Duplicates::default();
        // The first conflicts by sample index; a max-heap drops the largest above the limit.
        let mut examples: std::collections::BinaryHeap<(usize, usize)> = std::collections::BinaryHeap::new();
        let mut judge = |i: usize, first: usize| {
            let (a, b) = (frame.values[first], frame.values[i]);
            let same = (a.is_nan() && b.is_nan()) || (a - b).abs() <= self.conflict_tolerance;
            if same && frame.quality[first] == frame.quality[i] {
                d.exact += 1;
            } else {
                d.conflicts += 1;
                examples.push((i, first));
                if examples.len() > self.max_examples {
                    examples.pop();
                }
            }
        };
        if in_order {
            let mut first = 0usize;
            for i in 1..frame.len() {
                if frame.ts[i] == frame.ts[first] {
                    judge(i, first);
                } else {
                    first = i;
                }
            }
        } else {
            let mut order: Vec<usize> = (0..frame.len()).collect();
            order.sort_by_key(|&i| frame.ts[i]);
            let mut first = 0usize;
            for k in 1..order.len() {
                if frame.ts[order[k]] == frame.ts[order[first]] {
                    judge(order[k], order[first]);
                } else {
                    first = k;
                }
            }
        }
        d.conflict_examples = examples.into_sorted_vec();
        d
    }
}

impl Check for TimestampIntegrity {
    fn id(&self) -> &'static str {
        ID
    }
    fn dimension(&self) -> Dimension {
        Dimension::Integrity
    }
    fn default_severity(&self) -> Severity {
        self.severity
    }

    fn run(&self, frame: &SeriesFrame, ctx: &CheckContext) -> Result<CheckOutput> {
        let mut out = CheckOutput::default();
        let n = frame.len();
        if n == 0 {
            return Ok(out);
        }
        // Out-of-order: count descents in delivery order.
        let mut descents = 0usize;
        let mut descent_examples = Vec::new();
        for w in frame.ts.windows(2) {
            if w[1] < w[0] {
                descents += 1;
                if descent_examples.len() < self.max_examples {
                    descent_examples.push(w[1]);
                }
            }
        }
        let dup = self.duplicates(frame, descents == 0);
        let (exact, conflicts) = (dup.exact, dup.conflicts);
        let conflict_examples: Vec<serde_json::Value> = dup
            .conflict_examples
            .iter()
            .map(|&(i, first)| serde_json::json!({"ts": frame.ts[i], "values": [frame.values[first], frame.values[i]]}))
            .collect();
        out.metrics.push(metric(ID, frame, "exact_duplicates", ctx.window.end, exact as f64));
        out.metrics.push(metric(ID, frame, "conflicting_duplicates", ctx.window.end, conflicts as f64));
        out.metrics.push(metric(ID, frame, "out_of_order", ctx.window.end, descents as f64));

        let w = ctx.window;
        if conflicts > 0 {
            out.findings.push(Finding::new(
                ID,
                &frame.meta.id,
                Dimension::Integrity,
                self.severity,
                w,
                conflicts as f64 / n as f64,
                format!("{conflicts} timestamps carry conflicting values (same time, different value)"),
                serde_json::json!({"conflicting_duplicates": conflicts, "examples": conflict_examples}),
            ));
        }
        if exact > 0 && !self.allow_exact_duplicates {
            out.findings.push(Finding::new(
                ID,
                &frame.meta.id,
                Dimension::Integrity,
                Severity::Low,
                w,
                exact as f64 / n as f64,
                format!("{exact} exact duplicate samples"),
                serde_json::json!({"exact_duplicates": exact}),
            ));
        }
        if descents > 0 {
            out.findings.push(Finding::new(
                ID,
                &frame.meta.id,
                Dimension::Integrity,
                Severity::Medium,
                w,
                descents as f64 / n as f64,
                format!("{descents} samples arrived out of chronological order"),
                serde_json::json!({"out_of_order": descents, "examples": descent_examples}),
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

    /// The implementation before spec 050: a map from each timestamp to its first index.
    fn duplicates_by_map(c: &TimestampIntegrity, frame: &SeriesFrame) -> Duplicates {
        let mut seen: std::collections::HashMap<i64, usize> = std::collections::HashMap::new();
        let mut d = Duplicates::default();
        for i in 0..frame.len() {
            match seen.get(&frame.ts[i]) {
                None => {
                    seen.insert(frame.ts[i], i);
                }
                Some(&j) => {
                    let (a, b) = (frame.values[j], frame.values[i]);
                    let same = (a.is_nan() && b.is_nan()) || (a - b).abs() <= c.conflict_tolerance;
                    if same && frame.quality[j] == frame.quality[i] {
                        d.exact += 1;
                    } else {
                        d.conflicts += 1;
                        if d.conflict_examples.len() < c.max_examples {
                            d.conflict_examples.push((i, j));
                        }
                    }
                }
            }
        }
        d
    }

    /// Both ways of finding duplicates give what the map gave: counts and examples, for
    /// ordered and shuffled deliveries, with many duplicates per timestamp, NaN and bad quality.
    #[test]
    fn duplicates_match_the_map_they_replace() {
        use crate::synth::Rng;
        use crate::{Quality, SeriesMeta};
        let mut rng = Rng::new(11);
        for round in 0..300 {
            let n = rng.below(60);
            let mut ts: Vec<i64> = (0..n).map(|_| rng.below(12) as i64).collect();
            if round % 2 == 0 {
                ts.sort_unstable();
            }
            let values: Vec<f64> = (0..n).map(|_| [0.0, 1.0, 1.05, f64::NAN][rng.below(4)]).collect();
            let quality: Vec<Quality> =
                (0..n).map(|_| if rng.below(5) == 0 { Quality::Bad } else { Quality::Good }).collect();
            let in_order = ts.windows(2).all(|w| w[0] <= w[1]);
            let f = SeriesFrame::new(SeriesMeta::new("s"), ts, values, quality).unwrap();
            for c in [
                TimestampIntegrity::default(),
                TimestampIntegrity { conflict_tolerance: 0.1, max_examples: 3, ..Default::default() },
                TimestampIntegrity { max_examples: 0, ..Default::default() },
            ] {
                let expected = duplicates_by_map(&c, &f);
                assert_eq!(c.duplicates(&f, false), expected, "sorted index, {f:?}");
                if in_order {
                    assert_eq!(c.duplicates(&f, true), expected, "one pass, {f:?}");
                }
            }
        }
    }

    #[test]
    fn clean_passes() {
        let f = base(100);
        assert!(ids(&TimestampIntegrity::default().run(&f, &ctx(&f)).unwrap(), ID).is_empty());
    }

    #[test]
    fn exact_duplicates_only_metric_by_default() {
        let mut f = base(100);
        inject::duplicate(&mut f, 10, 3);
        let out = TimestampIntegrity::default().run(&f, &ctx(&f)).unwrap();
        // The appended duplicates also create out-of-order descents (appended at the end).
        assert!(ids(&out, ID).iter().all(|x| x.evidence.get("out_of_order").is_some()));
        assert!(out.metrics.iter().any(|m| m.name == "exact_duplicates" && m.value == 3.0));
    }

    #[test]
    fn conflicts_and_order() {
        let mut f = base(100);
        inject::conflicting_duplicate(&mut f, 5, 1.0);
        inject::swap(&mut f, 20, 21);
        let out = TimestampIntegrity::default().run(&f, &ctx(&f)).unwrap();
        let fs = ids(&out, ID);
        assert!(fs.iter().any(|x| x.evidence["conflicting_duplicates"] == 1));
        assert!(fs.iter().any(|x| x.evidence["out_of_order"].as_u64().is_some_and(|n| n >= 1)));
    }
}
