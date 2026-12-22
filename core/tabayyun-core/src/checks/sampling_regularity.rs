//! `tby.sampling_regularity` — jitter, sampling-interval changes and the expected samples per
//! local day (catalogue #5, part (c) added by spec 058).
//!
//! Days are local days of the check's `timezone` (default UTC): a clock-change day is 23 h or
//! 25 h long, so a regular series is expected to hold 92 or 100 quarter-hours there instead of
//! 96. A day is judged when the evaluation window covers all of its expected grid positions;
//! its samples are counted as they are (a missing sample is also the completeness check's
//! finding).

use super::{expected_interval, metric, Check, CheckContext, CheckOutput};
use crate::error::{Error, Result};
use crate::finding::{Dimension, Finding, Severity, Window};
use crate::frame::{modal_interval, SeriesFrame};
use crate::time::{format_duration, NS_PER_DAY, NS_PER_SEC};
use chrono::{Datelike, NaiveDate, TimeZone};
use chrono_tz::Tz;
use serde::{Deserialize, Serialize};
use std::str::FromStr;

pub const ID: &str = "tby.sampling_regularity";

#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(default)]
pub struct SamplingRegularity {
    /// Relative tolerance around the expected interval for an IAT to count as regular.
    pub jitter_tol: f64,
    /// Below this share of regular IATs a finding is raised.
    pub min_regularity: f64,
    /// Segment length (ns) used to detect a changed sampling interval.
    pub segment_ns: i64,
    /// A segment whose modal interval differs from the expected one by more than this
    /// relative amount is reported as an interval change.
    pub change_tol: f64,
    /// IANA zone of the local days whose expected sample count is judged (spec 058).
    pub timezone: String,
    pub severity: Severity,
}

impl Default for SamplingRegularity {
    fn default() -> Self {
        Self {
            jitter_tol: 0.10,
            min_regularity: 0.90,
            segment_ns: NS_PER_DAY,
            change_tol: 0.25,
            timezone: "UTC".into(),
            severity: Severity::Medium,
        }
    }
}

/// The zone a configured timezone name stands for, or `InvalidParams`.
pub(crate) fn zone(name: &str) -> Result<Tz> {
    Tz::from_str(name.trim())
        .map_err(|_| Error::InvalidParams { check: ID.into(), reason: format!("unknown timezone: {name}") })
}

/// The local date of an instant in `tz` (UTC's date when the instant is outside the zone's
/// representable range).
fn local_date(tz: Tz, ts_ns: i64) -> NaiveDate {
    let secs = ts_ns.div_euclid(NS_PER_SEC);
    let nanos = ts_ns.rem_euclid(NS_PER_SEC) as u32;
    match tz.timestamp_opt(secs, nanos) {
        chrono::LocalResult::Single(dt) => dt.date_naive(),
        chrono::LocalResult::Ambiguous(dt, _) => dt.date_naive(),
        chrono::LocalResult::None => chrono::DateTime::from_timestamp(secs, nanos)
            .map(|d| d.date_naive())
            .unwrap_or_else(|| NaiveDate::from_ymd_opt(1970, 1, 1).expect("a valid date")),
    }
}

/// First instant (ns since the epoch) whose local date in `tz` is `date`.
///
/// Binary search over UTC seconds in a ±18 h window around the date's UTC midnight, which
/// holds the start for every offset in use (-12 h to +14 h). A midnight that the tz database
/// skips (the day starts at 01:00, Africa/Cairo) or repeats (the first of the two) still has
/// exactly one answer: the first instant whose local date is the day.
fn local_day_start_ns(tz: Tz, date: NaiveDate) -> i64 {
    let midnight_utc = date.and_hms_opt(0, 0, 0).expect("midnight is a valid time").and_utc().timestamp();
    let mut lo = midnight_utc.saturating_sub(18 * 3600);
    let mut hi = midnight_utc.saturating_add(18 * 3600);
    while hi - lo > 1 {
        let mid = lo + (hi - lo) / 2;
        if local_date(tz, mid.saturating_mul(NS_PER_SEC)) >= date {
            hi = mid;
        } else {
            lo = mid;
        }
    }
    hi.saturating_mul(NS_PER_SEC)
}

impl SamplingRegularity {
    /// Parameters are checked when the check is built: the tolerance values and the zone.
    pub(crate) fn validate(&self) -> Result<()> {
        let invalid = |reason: &str| Error::InvalidParams { check: ID.into(), reason: reason.into() };
        if !(self.jitter_tol.is_finite() && self.jitter_tol >= 0.0) {
            return Err(invalid("jitter_tol must be a number of 0 or more"));
        }
        if !(self.min_regularity >= 0.0 && self.min_regularity <= 1.0) {
            return Err(invalid("min_regularity must be between 0 and 1"));
        }
        if !(self.change_tol.is_finite() && self.change_tol >= 0.0) {
            return Err(invalid("change_tol must be a number of 0 or more"));
        }
        if self.segment_ns <= 0 {
            return Err(invalid("segment_ns must be at least 1"));
        }
        zone(&self.timezone).map(drop)
    }

    /// Part (c): one finding per local day whose sample count is not the day's length divided
    /// by the expected interval (96 on a 24 h day, 92/100 on a clock-change day for quarter-hours).
    fn day_counts(&self, f: &SeriesFrame, interval: i64, tz: Tz, ctx: &CheckContext, out: &mut CheckOutput) {
        // A day is something between a 22 h and a 26 h long after a clock change.
        const DAY_MIN: i64 = NS_PER_DAY - 2 * crate::time::NS_PER_HOUR;
        const DAY_MAX: i64 = NS_PER_DAY + 2 * crate::time::NS_PER_HOUR;
        if interval <= 0 || interval > NS_PER_DAY || NS_PER_DAY % interval != 0 || f.ts.is_empty() {
            return;
        }
        // The local days that hold a sample (the normalized frame is strictly increasing): a
        // day without any sample is the completeness check's finding, not judged here. A
        // sample belongs to the grid position nearest to it — the bucket `[start - interval/2,
        // end - interval/2)` — so its day is the local date of `ts + interval/2`; a midnight
        // sample that jitters backwards must not make the empty day before it a candidate.
        let mut days: Vec<NaiveDate> = Vec::new();
        let mut last: Option<NaiveDate> = None;
        for &ts in &f.ts {
            let date = local_date(tz, ts.saturating_add(interval / 2));
            if last != Some(date) {
                days.push(date);
                last = Some(date);
            }
        }
        for day in days {
            let Some(next) = day.succ_opt() else { continue };
            let (start, end) = (local_day_start_ns(tz, day), local_day_start_ns(tz, next));
            // In i128: an instant near `i64::MAX` must not overflow the differences.
            let length = i128::from(end) - i128::from(start);
            if length < i128::from(DAY_MIN)
                || length > i128::from(DAY_MAX)
                || length % i128::from(interval) != 0
            {
                continue;
            }
            let expected = (length / i128::from(interval)) as i64;
            let last_position = i128::from(start) + i128::from(expected - 1) * i128::from(interval);
            // Every expected position of the day lies in the evaluation window.
            if start < ctx.window.start || last_position >= i128::from(ctx.window.end) {
                continue;
            }
            // A sample belongs to the local day whose grid position is nearest to it: count
            // the samples in `[start - interval/2, end - interval/2)` so that jitter around
            // midnight (part (a) allows ±jitter_tol of the interval) cannot move a midnight
            // sample into the neighbouring day and make a complete day read 1441 / 1439.
            let half = i128::from(interval / 2);
            let from = f.ts.partition_point(|&t| i128::from(t) < i128::from(start) - half);
            let to = f.ts.partition_point(|&t| i128::from(t) < i128::from(end) - half);
            let observed = (to - from) as i64;
            out.metrics.push(metric(ID, f, "day_intervals", start, observed as f64));
            if observed != expected {
                let date_text = format!("{:04}-{:02}-{:02}", day.year(), day.month(), day.day());
                let window = Window::new(start, end);
                out.findings.push(Finding::new(
                    ID,
                    &f.meta.id,
                    Dimension::Integrity,
                    self.severity,
                    window,
                    ctx.window.overlap_fraction(&window),
                    format!(
                        "{date_text} has {observed} intervals in {}, expected {expected} (a {} day)",
                        self.timezone.trim(),
                        format_duration(length as i64)
                    ),
                    serde_json::json!({
                        "day": start, "local_date": date_text, "observed": observed,
                        "expected": expected, "timezone": self.timezone.trim(),
                        "day_seconds": length as f64 / NS_PER_SEC as f64,
                        "interval_ns": interval,
                    }),
                ));
            }
        }
    }
}

impl Check for SamplingRegularity {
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
        self.validate()?;
        let mut out = CheckOutput::default();
        let (f, _) = frame.normalized();
        if f.len() < 3 {
            return Ok(out);
        }
        let Some(expected) = expected_interval(&f, ctx) else { return Ok(out) };
        let iats: Vec<i64> = crate::time::steps(&f.ts).collect();
        // Gaps (handled by completeness) are excluded from the regularity statistic.
        let gap_cut = expected.saturating_mul(3);
        let considered: Vec<i64> = iats.iter().copied().filter(|d| *d <= gap_cut).collect();
        let regular = considered
            .iter()
            .filter(|d| ((**d - expected).abs() as f64) <= self.jitter_tol * expected as f64)
            .count();
        let regularity = if considered.is_empty() { 1.0 } else { regular as f64 / considered.len() as f64 };
        out.metrics.push(metric(ID, &f, "regularity", ctx.window.end, regularity));

        if regularity < self.min_regularity {
            out.findings.push(Finding::new(
                ID, &f.meta.id, Dimension::Integrity, self.severity, ctx.window,
                (1.0 - regularity) * 0.5,
                format!("Only {:.1}% of samples arrive within ±{:.0}% of the expected {} interval",
                    regularity * 100.0, self.jitter_tol * 100.0, format_duration(expected)),
                serde_json::json!({"regularity": regularity, "expected_interval_ns": expected, "jitter_tol": self.jitter_tol}),
            ));
        }

        // Expected samples per local day (spec 058): only for an interval that divides a day.
        self.day_counts(&f, expected, zone(&self.timezone)?, ctx, &mut out);

        // Interval change: modal IAT per segment vs expected.
        let start = f.ts[0];
        let mut seg_start_idx = 0usize;
        let mut seg_no = 0i64;
        let mut changes: Vec<(Window, i64)> = Vec::new();
        for i in 0..=f.len() {
            let boundary =
                i == f.len() || f.ts[i].saturating_sub(start) >= (seg_no + 1).saturating_mul(self.segment_ns);
            if boundary {
                if i - seg_start_idx >= 8 {
                    if let Some(m) = modal_interval(&f.ts[seg_start_idx..i]) {
                        if ((m - expected).abs() as f64) > self.change_tol * expected as f64 {
                            let w = Window::new(
                                f.ts[seg_start_idx],
                                if i < f.len() { f.ts[i] } else { f.ts[i - 1].saturating_add(m) },
                            );
                            changes.push((w, m));
                        }
                    }
                }
                seg_start_idx = i;
                seg_no += 1;
                if i == f.len() {
                    break;
                }
            }
        }
        // Merge adjacent segments with the same new interval.
        let mut merged: Vec<(Window, i64)> = Vec::new();
        for (w, m) in changes {
            if let Some((lw, lm)) = merged.last_mut() {
                if *lm == m && lw.end == w.start {
                    lw.end = w.end;
                    continue;
                }
            }
            merged.push((w, m));
        }
        for (w, m) in merged {
            out.findings.push(Finding::new(
                ID,
                &f.meta.id,
                Dimension::Integrity,
                self.severity,
                w,
                ctx.window.overlap_fraction(&w) * 0.5,
                format!(
                    "Sampling interval changed from {} to {}",
                    format_duration(expected),
                    format_duration(m)
                ),
                serde_json::json!({"expected_interval_ns": expected, "observed_interval_ns": m}),
            ));
        }
        Ok(out)
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::checks::testutil::*;
    use crate::frame::SeriesMeta;
    use crate::quality::Quality;
    use crate::synth::Rng;
    use crate::time::{NS_PER_HOUR, NS_PER_MIN};

    #[test]
    fn regular_passes() {
        let f = base(500);
        assert!(ids(&SamplingRegularity::default().run(&f, &ctx(&f)).unwrap(), ID).is_empty());
    }

    #[test]
    fn jitter_flagged() {
        let mut f = base(500);
        let mut rng = Rng::new(7);
        for t in f.ts.iter_mut() {
            *t += (rng.uniform() * 30.0 * NS_PER_SEC as f64) as i64; // up to 50 % jitter
        }
        let out = SamplingRegularity::default().run(&f, &ctx(&f)).unwrap();
        assert!(ids(&out, ID).iter().any(|x| x.evidence.get("regularity").is_some()));
    }

    #[test]
    fn interval_change_flagged() {
        let mut f = base(3 * 1440);
        // Third day: every 5 minutes instead of every minute → thin the last day.
        let cut = 2 * 1440;
        let keep: Vec<usize> = (0..f.len()).filter(|i| *i < cut || (*i - cut) % 5 == 0).collect();
        f.ts = keep.iter().map(|&i| f.ts[i]).collect();
        f.values = keep.iter().map(|&i| f.values[i]).collect();
        f.quality = keep.iter().map(|&i| f.quality[i]).collect();
        let out = SamplingRegularity::default().run(&f, &ctx(&f)).unwrap();
        let c: Vec<_> =
            ids(&out, ID).into_iter().filter(|x| x.evidence.get("observed_interval_ns").is_some()).collect();
        assert_eq!(c.len(), 1, "{:?}", out.findings);
        assert_eq!(c[0].evidence["observed_interval_ns"], serde_json::json!(5 * 60 * NS_PER_SEC));
    }

    /// A regular frame of `interval_ns` from `start_ns` up to (not including) `end_ns`.
    fn series(start_ns: i64, end_ns: i64, interval_ns: i64) -> SeriesFrame {
        let n = (end_ns - start_ns) / interval_ns;
        let ts: Vec<i64> = (0..n).map(|i| start_ns + i * interval_ns).collect();
        let values = vec![1.0; ts.len()];
        let meta = SeriesMeta { expected_interval_ns: None, ..SeriesMeta::new("meter") };
        SeriesFrame::with_default_quality(meta, ts, values).expect("generated lengths match")
    }

    /// The UTC instant of a local midnight in `tz` as the check computes it, for building frames.
    fn midnight(tz: &str, y: i32, m: u32, d: u32) -> i64 {
        local_day_start_ns(zone(tz).unwrap(), NaiveDate::from_ymd_opt(y, m, d).unwrap())
    }

    fn berlin() -> SamplingRegularity {
        SamplingRegularity { timezone: "Europe/Berlin".into(), ..Default::default() }
    }

    #[test]
    fn dst_spring_forward_day_passes() {
        // 28–30 March 2026 in Europe/Berlin: 24 h, 23 h, 24 h → 96, 92, 96 quarter-hours.
        let f = series(
            midnight("Europe/Berlin", 2026, 3, 28),
            midnight("Europe/Berlin", 2026, 3, 31),
            15 * NS_PER_MIN,
        );
        assert_eq!(f.len(), 96 + 92 + 96);
        let out = berlin().run(&f, &ctx(&f)).unwrap();
        assert!(out.findings.is_empty(), "{:?}", out.findings);
        let counts: Vec<f64> =
            out.metrics.iter().filter(|m| m.name == "day_intervals").map(|m| m.value).collect();
        assert_eq!(counts, vec![96.0, 92.0, 96.0]);
    }

    #[test]
    fn dst_fall_back_day_passes() {
        // 24–26 October 2026: 24 h, 25 h, 24 h → 96, 100, 96.
        let f = series(
            midnight("Europe/Berlin", 2026, 10, 24),
            midnight("Europe/Berlin", 2026, 10, 27),
            15 * NS_PER_MIN,
        );
        assert_eq!(f.len(), 96 + 100 + 96);
        let out = berlin().run(&f, &ctx(&f)).unwrap();
        assert!(out.findings.is_empty(), "{:?}", out.findings);
        let counts: Vec<f64> =
            out.metrics.iter().filter(|m| m.name == "day_intervals").map(|m| m.value).collect();
        assert_eq!(counts, vec![96.0, 100.0, 96.0]);
    }

    #[test]
    fn normal_day_missing_an_interval_is_flagged() {
        let mut f = series(
            midnight("Europe/Berlin", 2026, 1, 1),
            midnight("Europe/Berlin", 2026, 1, 4),
            15 * NS_PER_MIN,
        );
        // Drop one quarter-hour in the middle day.
        let drop = 96 + 40;
        f.ts.remove(drop);
        f.values.remove(drop);
        f.quality.remove(drop);
        let out = berlin().run(&f, &ctx(&f)).unwrap();
        let fs = ids(&out, ID);
        assert_eq!(fs.len(), 1, "{:?}", out.findings);
        assert_eq!(fs[0].evidence["local_date"], "2026-01-02");
        assert_eq!(fs[0].evidence["observed"], 95);
        assert_eq!(fs[0].evidence["expected"], 96);
        assert_eq!(fs[0].evidence["timezone"], "Europe/Berlin");
        assert_eq!(fs[0].evidence["day_seconds"], 86400.0);
        assert!(fs[0].summary.contains("95") && fs[0].summary.contains("96"));
    }

    #[test]
    fn hourly_market_day_with_23_intervals_is_flagged() {
        // An hourly market series (MTU 60 min) in Europe/Berlin: three days, one hour missing
        // in the middle day (spec 084: market-interval counts).
        let mut f =
            series(midnight("Europe/Berlin", 2026, 1, 5), midnight("Europe/Berlin", 2026, 1, 8), NS_PER_HOUR);
        assert_eq!(f.len(), 3 * 24);
        let drop = 24 + 7;
        f.ts.remove(drop);
        f.values.remove(drop);
        f.quality.remove(drop);
        let out = berlin().run(&f, &ctx(&f)).unwrap();
        let fs = ids(&out, ID);
        assert_eq!(fs.len(), 1, "{:?}", out.findings);
        assert_eq!(fs[0].evidence["local_date"], "2026-01-06");
        assert_eq!(fs[0].evidence["observed"], 23);
        assert_eq!(fs[0].evidence["expected"], 24);
        assert!(fs[0].summary.contains("23") && fs[0].summary.contains("24"));
    }

    #[test]
    fn spring_forward_day_padded_to_96_is_flagged() {
        // A spring-forward day wrongly padded to 96 samples: 96 vs the 92 the 23 h day holds.
        let day29 = midnight("Europe/Berlin", 2026, 3, 29);
        let mut f = series(
            midnight("Europe/Berlin", 2026, 3, 28),
            midnight("Europe/Berlin", 2026, 3, 31),
            15 * NS_PER_MIN,
        );
        for k in 0..4i64 {
            // Off-grid fillers inside 29 March that keep the timestamps sorted.
            let t = day29 + k * NS_PER_MIN + 30 * NS_PER_SEC;
            let at = f.ts.partition_point(|&x| x <= t);
            f.ts.insert(at, t);
            f.values.insert(at, 1.0);
            f.quality.insert(at, Quality::Good);
        }
        let out = berlin().run(&f, &ctx(&f)).unwrap();
        let fs = ids(&out, ID);
        assert_eq!(fs.len(), 1, "{:?}", out.findings);
        assert_eq!(fs[0].evidence["local_date"], "2026-03-29");
        assert_eq!(fs[0].evidence["observed"], 96);
        assert_eq!(fs[0].evidence["expected"], 92);
        assert_eq!(fs[0].evidence["day_seconds"], 23.0 * 3600.0);
    }

    #[test]
    fn utc_day_with_92_samples_is_flagged() {
        let start = midnight("UTC", 2026, 1, 1);
        let end = midnight("UTC", 2026, 1, 3);
        // A 92-interval day in UTC: remove 4 quarter-hours inside 2 January.
        let mut f = series(start, end, 15 * NS_PER_MIN);
        let drop_from = 96 + 40;
        f.ts.drain(drop_from..drop_from + 4);
        f.values.drain(drop_from..drop_from + 4);
        f.quality.drain(drop_from..drop_from + 4);
        let out = SamplingRegularity::default().run(&f, &ctx(&f)).unwrap();
        let fs = ids(&out, ID);
        assert_eq!(fs.len(), 1, "{:?}", out.findings);
        assert_eq!(fs[0].evidence["local_date"], "2026-01-02");
        assert_eq!(fs[0].evidence["observed"], 92);
        assert_eq!(fs[0].evidence["expected"], 96);
        assert_eq!(fs[0].evidence["timezone"], "UTC");
    }

    #[test]
    fn partial_edge_days_are_not_judged() {
        let start = midnight("UTC", 2026, 1, 1);
        // Exactly one whole UTC day and one hour of the next: only the whole day is judged.
        let f = series(start, start + NS_PER_DAY + NS_PER_HOUR, 15 * NS_PER_MIN);
        let out = SamplingRegularity::default().run(&f, &ctx(&f)).unwrap();
        assert!(out.findings.is_empty(), "{:?}", out.findings);
        let days: Vec<&crate::finding::Metric> =
            out.metrics.iter().filter(|m| m.name == "day_intervals").collect();
        assert_eq!(days.len(), 1);
        assert_eq!(days[0].ts, start);
        assert_eq!(days[0].value, 96.0);
    }

    #[test]
    fn jittered_complete_days_pass() {
        // 1–4 January 2026 UTC, quarter-hours. Jitter of -2 s (well inside jitter_tol 10 %)
        // puts the midnight samples of 2 and 3 January at 23:59:58 of the day before; counted
        // as raw timestamps the days read 97, 96 and 95. Every day is complete (96).
        let mut f = series(midnight("UTC", 2026, 1, 1), midnight("UTC", 2026, 1, 4), 15 * NS_PER_MIN);
        assert_eq!(f.len(), 3 * 96);
        for k in [96usize, 192] {
            f.ts[k] -= 2 * NS_PER_SEC;
        }
        let out = SamplingRegularity::default().run(&f, &ctx(&f)).unwrap();
        assert!(out.findings.is_empty(), "{:?}", out.findings);
        let counts: Vec<f64> =
            out.metrics.iter().filter(|m| m.name == "day_intervals").map(|m| m.value).collect();
        assert_eq!(counts, vec![96.0, 96.0, 96.0]);
    }

    #[test]
    fn a_gap_day_beside_a_jittered_midnight_is_not_judged() {
        // 1–4 January 2026 UTC, quarter-hours. 2 January has no samples at all (the completeness
        // check's finding), and the 00:00 sample of 3 January jitters 2 s back to 2 January
        // 23:59:58. The raw local date would make 2 January a candidate day and judge it with
        // 0 intervals; the nearest-grid bucket puts the sample in 3 January.
        let mut f = series(midnight("UTC", 2026, 1, 1), midnight("UTC", 2026, 1, 4), 15 * NS_PER_MIN);
        f.ts.drain(96..192);
        f.values.drain(96..192);
        f.quality.drain(96..192);
        f.ts[96] -= 2 * NS_PER_SEC;
        let out = SamplingRegularity::default().run(&f, &ctx(&f)).unwrap();
        assert!(out.findings.is_empty(), "{:?}", out.findings);
        let counts: Vec<f64> =
            out.metrics.iter().filter(|m| m.name == "day_intervals").map(|m| m.value).collect();
        assert_eq!(counts, vec![96.0, 96.0]);
    }

    #[test]
    fn half_hour_dst_spring_forward_day_passes() {
        // 28–30 March 2026 in Europe/Berlin at half-hours: 48, 46, 48.
        let f = series(
            midnight("Europe/Berlin", 2026, 3, 28),
            midnight("Europe/Berlin", 2026, 3, 31),
            30 * NS_PER_MIN,
        );
        assert_eq!(f.len(), 48 + 46 + 48);
        let out = berlin().run(&f, &ctx(&f)).unwrap();
        assert!(out.findings.is_empty(), "{:?}", out.findings);
        let counts: Vec<f64> =
            out.metrics.iter().filter(|m| m.name == "day_intervals").map(|m| m.value).collect();
        assert_eq!(counts, vec![48.0, 46.0, 48.0]);
    }

    #[test]
    fn skipped_local_midnight_day_passes() {
        // Africa/Cairo skips 00:00 on 24 April 2026 (clocks go to 01:00): 23, 24, 25 April
        // are 24 h, 23 h, 24 h → 96, 92, 96 quarter-hours.
        let f = series(
            midnight("Africa/Cairo", 2026, 4, 23),
            midnight("Africa/Cairo", 2026, 4, 26),
            15 * NS_PER_MIN,
        );
        assert_eq!(f.len(), 96 + 92 + 96);
        let c = SamplingRegularity { timezone: "Africa/Cairo".into(), ..Default::default() };
        let out = c.run(&f, &ctx(&f)).unwrap();
        assert!(out.findings.is_empty(), "{:?}", out.findings);
        let counts: Vec<f64> =
            out.metrics.iter().filter(|m| m.name == "day_intervals").map(|m| m.value).collect();
        assert_eq!(counts, vec![96.0, 92.0, 96.0]);
    }

    #[test]
    fn zero_min_regularity_switches_part_a_off() {
        let c = SamplingRegularity { min_regularity: 0.0, ..Default::default() };
        assert!(c.validate().is_ok());
        assert!(SamplingRegularity { min_regularity: 1.01, ..Default::default() }.validate().is_err());
    }

    #[test]
    fn non_dividing_interval_judges_no_day() {
        // Seven-minute steps do not divide a day: no day has a fixed count.
        let start = midnight("UTC", 2026, 1, 1);
        let f = series(start, start + 2 * NS_PER_DAY, 7 * NS_PER_MIN);
        let out = SamplingRegularity::default().run(&f, &ctx(&f)).unwrap();
        assert!(!out.metrics.iter().any(|m| m.name == "day_intervals"));
        assert!(ids(&out, ID).iter().all(|x| x.evidence.get("local_date").is_none()));
    }
}
